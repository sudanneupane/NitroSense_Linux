// SPDX-License-Identifier: GPL-2.0-only
/*
 * nitrosense_wmi.c - Acer NitroSense v3.1 WMI hardware control driver
 *
 * Target hardware: Acer Nitro AN515-44 (and compatible Octavia/NitroSense v3.1)
 * Interfaces (from static analysis of NitroSense.exe, PSSvc.exe, PSAdminAgent.exe):
 *   - AcerGamingFunction (7A4DDFE7-5B5D-40B4-8595-4408E0CC7F56)
 *   - APGeAction         (61EF69EA-865C-4BC3-A502-A0DEBA0CB531)
 */

#include <linux/acpi.h>
#include <linux/device.h>
#include <linux/hwmon.h>
#include <linux/hwmon-sysfs.h>
#include <linux/i8042.h>
#include <linux/init.h>
#include <linux/kernel.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/slab.h>
#include <linux/spinlock.h>
#include <linux/sysfs.h>
#include <linux/types.h>
#include <linux/wmi.h>
#include <linux/workqueue.h>

#include "wmi_ids.h"

#define DRV_NAME "nitrosense_wmi"

enum nitro_wmi_role {
	NITRO_ROLE_GAMING_FUNC = 1,
	NITRO_ROLE_APGE_ACTION = 2,
};

/* System_Health_Information_Index (NitroSense.CommonFunction) */
#define SYSINFO_CPU_TEMP  1
#define SYSINFO_CPU_FAN   2
#define SYSINFO_SYS_TEMP  3
#define SYSINFO_GPU_FAN   6
#define SYSINFO_GPU1_TEMP 10

/* Fan group bitmasks / shifts */
#define FAN_BEHAVIOR_CPU_BIT  BIT_ULL(0)
#define FAN_BEHAVIOR_GPU_BIT  BIT_ULL(3)
#define FAN_BEHAVIOR_ALL_MASK (FAN_BEHAVIOR_CPU_BIT | FAN_BEHAVIOR_GPU_BIT) /* 9 */

#define FAN_MODE_AUTO_VAL     1ULL
#define FAN_MODE_MAX_VAL      2ULL
#define FAN_MODE_CUSTOM_VAL   3ULL

#define FAN_SPEED_CPU_FLAG    1ULL
#define FAN_SPEED_GPU_FLAG    4ULL

/* Cached software state + mutex protecting WMI evaluation */
static DEFINE_MUTEX(nitro_wmi_lock);
static struct wmi_device *g_gaming_wdev;
static struct wmi_device *g_apge_wdev;

static char cur_fan_mode[16] = "auto";
static u8 cur_cpu_speed = 50;
static u8 cur_gpu_speed = 50;
static bool cur_lcd_overdrive;
static bool cur_kb_is_dynamic;
static u64 cur_kb_effect_payload;
static u8 cur_kb_brightness = 100;
static u8 cur_kb_zones[4][3] = {
	{ 255, 0, 0 },
	{ 255, 0, 0 },
	{ 255, 0, 0 },
	{ 255, 0, 0 },
};
static u8 cur_kb_zone_en[4] = { 1, 1, 1, 1 };
static int hw_kb_tracks = -1; /* -1=unknown, 0=static/stale readback, 1=live readback */
static int cur_bk_hotkey_num = -1; /* -1=unprobed, -2=unsupported, >=0=slot */

static int nitro_eval_u64(struct wmi_device *wdev, u32 method_id,
			  const void *in_buf, size_t in_len, u64 *out_val)
{
	struct acpi_buffer input = { in_len, (void *)in_buf };
	struct acpi_buffer output = { ACPI_ALLOCATE_BUFFER, NULL };
	union acpi_object *obj;
	acpi_status status;
	int ret = 0;

	if (!wdev)
		return -ENODEV;
	if (method_id == 0)
		return -EOPNOTSUPP;

	status = wmidev_evaluate_method(wdev, 0, method_id, &input, &output);
	if (ACPI_FAILURE(status)) {
		dev_err(&wdev->dev, "WMI method %u failed: %s\n",
			method_id, acpi_format_exception(status));
		return -EIO;
	}

	obj = output.pointer;
	if (!obj)
		return -ENODATA;

	if (obj->type == ACPI_TYPE_INTEGER) {
		*out_val = obj->integer.value;
	} else if (obj->type == ACPI_TYPE_BUFFER && obj->buffer.length >= 4) {
		u64 tmp = 0;
		size_t copy_len = min_t(size_t, obj->buffer.length, sizeof(tmp));

		memcpy(&tmp, obj->buffer.pointer, copy_len);
		*out_val = tmp;
	} else {
		ret = -EPROTO;
	}

	kfree(output.pointer);
	return ret;
}

static int nitro_query_sysinfo(u32 index, u32 *val_out)
{
	u32 arg = 1U | (index << 8);
	u64 res = 0;
	int ret;

	mutex_lock(&nitro_wmi_lock);
	ret = nitro_eval_u64(g_gaming_wdev, NITRO_MID_GET_GAMING_SYS_INFO,
			     &arg, sizeof(arg), &res);
	mutex_unlock(&nitro_wmi_lock);
	if (ret)
		return ret;

	if ((res & 0xffULL) != 0)
		return -EIO;

	*val_out = (u32)((res >> 8) & 0xffffULL);
	return 0;
}

static int nitro_set_fan_behavior(u64 payload)
{
	u64 res = 0;
	int ret;

	mutex_lock(&nitro_wmi_lock);
	ret = nitro_eval_u64(g_gaming_wdev, NITRO_MID_SET_GAMING_FAN_BEHAVIOR,
			     &payload, sizeof(payload), &res);
	mutex_unlock(&nitro_wmi_lock);
	if (ret)
		return ret;
	return ((res & 0xffULL) == 0) ? 0 : -EIO;
}

static int nitro_set_fan_speed(u64 group_flag, u8 percent)
{
	u64 payload;
	u64 res = 0;
	int ret;

	if (percent > 100)
		return -EINVAL;

	payload = group_flag | ((u64)percent << 8);
	mutex_lock(&nitro_wmi_lock);
	ret = nitro_eval_u64(g_gaming_wdev, NITRO_MID_SET_GAMING_FAN_SPEED,
			     &payload, sizeof(payload), &res);
	mutex_unlock(&nitro_wmi_lock);
	if (ret)
		return ret;
	return ((res & 0xffULL) == 0) ? 0 : -EIO;
}

/* ---------------- hwmon interface ---------------- */

static umode_t nitro_hwmon_is_visible(const void *data,
				      enum hwmon_sensor_types type,
				      u32 attr, int channel)
{
	if (NITRO_MID_GET_GAMING_SYS_INFO == 0)
		return 0;

	if (type == hwmon_temp && (attr == hwmon_temp_input || attr == hwmon_temp_label)) {
		if (channel >= 0 && channel <= 2)
			return 0444;
	}
	if (type == hwmon_fan && (attr == hwmon_fan_input || attr == hwmon_fan_label)) {
		if (channel >= 0 && channel <= 1)
			return 0444;
	}
	return 0;
}

static int nitro_hwmon_read(struct device *dev, enum hwmon_sensor_types type,
			    u32 attr, int channel, long *val)
{
	u32 raw = 0;
	int ret;

	if (type == hwmon_temp && attr == hwmon_temp_input) {
		u32 idx;

		if (channel == 0)
			idx = SYSINFO_CPU_TEMP;
		else if (channel == 1)
			idx = SYSINFO_GPU1_TEMP;
		else if (channel == 2)
			idx = SYSINFO_SYS_TEMP;
		else
			return -EINVAL;

		ret = nitro_query_sysinfo(idx, &raw);
		if (ret)
			return ret;
		*val = (long)raw * 1000L;
		return 0;
	}

	if (type == hwmon_fan && attr == hwmon_fan_input) {
		u32 idx = (channel == 0) ? SYSINFO_CPU_FAN : SYSINFO_GPU_FAN;

		ret = nitro_query_sysinfo(idx, &raw);
		if (ret)
			return ret;
		*val = (long)raw;
		return 0;
	}

	return -EOPNOTSUPP;
}

static int nitro_hwmon_read_string(struct device *dev,
				   enum hwmon_sensor_types type,
				   u32 attr, int channel, const char **str)
{
	if (type == hwmon_temp && attr == hwmon_temp_label) {
		static const char * const labels[] = { "CPU", "GPU", "System" };
		*str = labels[channel];
		return 0;
	}
	if (type == hwmon_fan && attr == hwmon_fan_label) {
		static const char * const labels[] = { "CPU Fan", "GPU Fan" };
		*str = labels[channel];
		return 0;
	}
	return -EOPNOTSUPP;
}

static const struct hwmon_ops nitro_hwmon_ops = {
	.is_visible = nitro_hwmon_is_visible,
	.read = nitro_hwmon_read,
	.read_string = nitro_hwmon_read_string,
};

static const struct hwmon_channel_info * const nitro_hwmon_info[] = {
	HWMON_CHANNEL_INFO(temp,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL),
	HWMON_CHANNEL_INFO(fan,
			   HWMON_F_INPUT | HWMON_F_LABEL,
			   HWMON_F_INPUT | HWMON_F_LABEL),
	NULL
};

static const struct hwmon_chip_info nitro_hwmon_chip_info = {
	.ops = &nitro_hwmon_ops,
	.info = nitro_hwmon_info,
};

/* ---------------- sysfs attributes ---------------- */

static ssize_t bmof_verified_show(struct device *dev,
				  struct device_attribute *attr, char *buf)
{
	return sysfs_emit(buf, "%d\n", NITRO_BMOF_VERIFIED);
}
static DEVICE_ATTR_RO(bmof_verified);

static ssize_t cpu_temp_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	u32 v = 0;
	int ret = nitro_query_sysinfo(SYSINFO_CPU_TEMP, &v);
	return ret ? ret : sysfs_emit(buf, "%u\n", v);
}
static DEVICE_ATTR_RO(cpu_temp);

static ssize_t gpu_temp_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	u32 v = 0;
	int ret = nitro_query_sysinfo(SYSINFO_GPU1_TEMP, &v);
	return ret ? ret : sysfs_emit(buf, "%u\n", v);
}
static DEVICE_ATTR_RO(gpu_temp);

static ssize_t sys_temp_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	u32 v = 0;
	int ret = nitro_query_sysinfo(SYSINFO_SYS_TEMP, &v);
	return ret ? ret : sysfs_emit(buf, "%u\n", v);
}
static DEVICE_ATTR_RO(sys_temp);

static ssize_t cpu_fan_rpm_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	u32 v = 0;
	int ret = nitro_query_sysinfo(SYSINFO_CPU_FAN, &v);
	return ret ? ret : sysfs_emit(buf, "%u\n", v);
}
static DEVICE_ATTR_RO(cpu_fan_rpm);

static ssize_t gpu_fan_rpm_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	u32 v = 0;
	int ret = nitro_query_sysinfo(SYSINFO_GPU_FAN, &v);
	return ret ? ret : sysfs_emit(buf, "%u\n", v);
}
static DEVICE_ATTR_RO(gpu_fan_rpm);

static ssize_t fan_mode_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	return sysfs_emit(buf, "%s\n", cur_fan_mode);
}

static ssize_t fan_mode_store(struct device *dev, struct device_attribute *attr,
			      const char *buf, size_t count)
{
	int cpu_auto = -1, gpu_auto = -1;
	u64 payload = 0;
	int ret;

	if (sysfs_streq(buf, "auto")) {
		payload = 0x00410009ULL;
		ret = nitro_set_fan_behavior(payload);
		if (!ret)
			strscpy(cur_fan_mode, "auto", sizeof(cur_fan_mode));
		return ret ? ret : count;
	}
	if (sysfs_streq(buf, "max")) {
		payload = 0x00820009ULL;
		ret = nitro_set_fan_behavior(payload);
		if (!ret)
			strscpy(cur_fan_mode, "max", sizeof(cur_fan_mode));
		return ret ? ret : count;
	}
	if (sysfs_streq(buf, "custom")) {
		payload = 0x00C30009ULL;
		ret = nitro_set_fan_behavior(payload);
		if (!ret)
			strscpy(cur_fan_mode, "custom", sizeof(cur_fan_mode));
		return ret ? ret : count;
	}

	/* Per-fan custom auto/manual: "cpu_auto:<0|1> gpu_auto:<0|1>" */
	if (sscanf(buf, "cpu_auto:%d gpu_auto:%d", &cpu_auto, &gpu_auto) == 2 &&
	    (cpu_auto == 0 || cpu_auto == 1) && (gpu_auto == 0 || gpu_auto == 1)) {
		u64 cm = cpu_auto ? FAN_MODE_AUTO_VAL : FAN_MODE_CUSTOM_VAL;
		u64 gm = gpu_auto ? FAN_MODE_AUTO_VAL : FAN_MODE_CUSTOM_VAL;

		payload = FAN_BEHAVIOR_ALL_MASK | (cm << 16) | (gm << 22);
		ret = nitro_set_fan_behavior(payload);
		if (!ret)
			strscpy(cur_fan_mode, "custom", sizeof(cur_fan_mode));
		return ret ? ret : count;
	}

	return -EINVAL;
}
static DEVICE_ATTR_RW(fan_mode);

static ssize_t fan_speed_cpu_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	return sysfs_emit(buf, "%u\n", cur_cpu_speed);
}

static ssize_t fan_speed_cpu_store(struct device *dev, struct device_attribute *attr,
				   const char *buf, size_t count)
{
	u8 pct;
	int ret = kstrtou8(buf, 10, &pct);

	if (ret || pct > 100)
		return -EINVAL;
	ret = nitro_set_fan_speed(FAN_SPEED_CPU_FLAG, pct);
	if (!ret)
		cur_cpu_speed = pct;
	return ret ? ret : count;
}
static DEVICE_ATTR_RW(fan_speed_cpu);

static ssize_t fan_speed_gpu_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	return sysfs_emit(buf, "%u\n", cur_gpu_speed);
}

static ssize_t fan_speed_gpu_store(struct device *dev, struct device_attribute *attr,
				   const char *buf, size_t count)
{
	u8 pct;
	int ret = kstrtou8(buf, 10, &pct);

	if (ret || pct > 100)
		return -EINVAL;
	ret = nitro_set_fan_speed(FAN_SPEED_GPU_FLAG, pct);
	if (!ret)
		cur_gpu_speed = pct;
	return ret ? ret : count;
}
static DEVICE_ATTR_RW(fan_speed_gpu);

static ssize_t coolboost_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	u32 arg = 519U; /* 0x207 */
	u64 res = 0;
	int ret;

	mutex_lock(&nitro_wmi_lock);
	ret = nitro_eval_u64(g_apge_wdev, NITRO_MID_APGE_GET_FUNCTION,
			     &arg, sizeof(arg), &res);
	mutex_unlock(&nitro_wmi_lock);
	if (ret)
		return ret;

	if ((res & 0xffULL) != 0)
		return -EIO;

	return sysfs_emit(buf, "%d\n", (((res >> 8) & 0xffULL) == 1) ? 1 : 0);
}

static ssize_t coolboost_store(struct device *dev, struct device_attribute *attr,
			       const char *buf, size_t count)
{
	bool en;
	u64 arg;
	u64 res = 0;
	int ret = kstrtobool(buf, &en);

	if (ret)
		return ret;

	arg = 7ULL | (en ? (1ULL << 16) : 0ULL);
	mutex_lock(&nitro_wmi_lock);
	ret = nitro_eval_u64(g_apge_wdev, NITRO_MID_APGE_SET_FUNCTION,
			     &arg, sizeof(arg), &res);
	mutex_unlock(&nitro_wmi_lock);
	if (ret)
		return ret;
	return ((res & 0xffULL) == 0) ? count : -EIO;
}
static DEVICE_ATTR_RW(coolboost);

static ssize_t lcd_overdrive_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	return sysfs_emit(buf, "%d\n", cur_lcd_overdrive ? 1 : 0);
}

static ssize_t lcd_overdrive_store(struct device *dev, struct device_attribute *attr,
				   const char *buf, size_t count)
{
	bool en;
	u64 arg;
	u64 res = 0;
	int ret = kstrtobool(buf, &en);

	if (ret)
		return ret;

	arg = 16ULL | (en ? (1ULL << 48) : 0ULL);
	mutex_lock(&nitro_wmi_lock);
	ret = nitro_eval_u64(g_gaming_wdev, NITRO_MID_SET_GAMING_PROFILE,
			     &arg, sizeof(arg), &res);
	mutex_unlock(&nitro_wmi_lock);
	if (ret)
		return ret;
	if ((res & 0xffULL) != 0)
		return -EIO;
	cur_lcd_overdrive = en;
	return count;
}
static DEVICE_ATTR_RW(lcd_overdrive);

static int nitro_eval_buf(struct wmi_device *wdev, u32 method_id,
			  const void *in_buf, size_t in_len,
			  u8 *out_buf, size_t out_cap, size_t *out_len)
{
	struct acpi_buffer input = { in_len, (void *)in_buf };
	struct acpi_buffer output = { ACPI_ALLOCATE_BUFFER, NULL };
	union acpi_object *obj;
	acpi_status status;
	int ret = 0;

	if (!wdev)
		return -ENODEV;
	if (method_id == 0)
		return -EOPNOTSUPP;

	status = wmidev_evaluate_method(wdev, 0, method_id, &input, &output);
	if (ACPI_FAILURE(status))
		return -EIO;

	obj = output.pointer;
	if (!obj)
		return -ENODATA;

	if (obj->type == ACPI_TYPE_BUFFER) {
		size_t n = min_t(size_t, obj->buffer.length, out_cap);

		memcpy(out_buf, obj->buffer.pointer, n);
		*out_len = n;
	} else if (obj->type == ACPI_TYPE_INTEGER) {
		size_t n = min_t(size_t, sizeof(u64), out_cap);

		memcpy(out_buf, &obj->integer.value, n);
		*out_len = n;
	} else {
		ret = -EPROTO;
	}

	kfree(output.pointer);
	return ret;
}

static int nitro_detect_bk_hotkey_locked(void)
{
	int n;
	int relaxed_n = -1;

	if (cur_bk_hotkey_num >= 0)
		return 0;
	if (cur_bk_hotkey_num == -2)
		return -EOPNOTSUPP;
	if (!g_apge_wdev)
		return -ENODEV;

	for (n = 0; n < 256; n++) {
		u32 arg = 1U | ((u32)n << 8) | 0x80000U;
		u64 res = 0;
		u64 br, to;

		if (nitro_eval_u64(g_apge_wdev, NITRO_MID_APGE_GET_FUNCTION,
				   &arg, sizeof(arg), &res) != 0)
			continue;
		if ((res & 0xffULL) != 0)
			continue;
		br = (res >> 32) & 0xffULL;
		to = (res >> 40) & 0xffULL;
		if (br <= 100 && (to == 0 || to == 30)) {
			cur_bk_hotkey_num = n;
			dev_info(&g_apge_wdev->dev,
				 "Detected APGe BK_Hotkey_Number=%d (res=0x%llx)\n",
				 n, (unsigned long long)res);
			return 0;
		}
		if (relaxed_n < 0 && br <= 100)
			relaxed_n = n;
	}

	if (relaxed_n >= 0) {
		cur_bk_hotkey_num = relaxed_n;
		dev_info(&g_apge_wdev->dev,
			 "Detected APGe BK_Hotkey_Number=%d (relaxed)\n",
			 relaxed_n);
		return 0;
	}

	cur_bk_hotkey_num = -2;
	dev_info(&g_apge_wdev->dev,
		 "APGe keyboard 30s backlight timeout not supported by BIOS (0..255)\n");
	return -EOPNOTSUPP;
}

static ssize_t apge_bk_probe_show(struct device *dev,
				  struct device_attribute *attr, char *buf)
{
	int n, len = 0;

	mutex_lock(&nitro_wmi_lock);
	if (!g_apge_wdev) {
		mutex_unlock(&nitro_wmi_lock);
		return -ENODEV;
	}
	for (n = 0; n < 256 && len < PAGE_SIZE - 64; n++) {
		u32 arg = 1U | ((u32)n << 8) | 0x80000U;
		u64 res = 0;

		if (nitro_eval_u64(g_apge_wdev, NITRO_MID_APGE_GET_FUNCTION,
				   &arg, sizeof(arg), &res) == 0 &&
		    (res & 0xffULL) == 0) {
			len += sysfs_emit_at(buf, len, "n=%d:0x%llx\n",
					     n, (unsigned long long)res);
		}
	}
	mutex_unlock(&nitro_wmi_lock);
	if (len == 0)
		return sysfs_emit(buf, "none\n");
	return len;
}
static DEVICE_ATTR_RO(apge_bk_probe);

static ssize_t kb_hw_state_show(struct device *dev,
				struct device_attribute *attr, char *buf)
{
	u8 raw[32] = { 0 };
	size_t raw_len = 0;
	int i, len = 0, ret;

	mutex_lock(&nitro_wmi_lock);
	ret = nitro_eval_buf(g_gaming_wdev, NITRO_MID_GET_GAMING_KB_BACKLIGHT,
			     NULL, 0, raw, sizeof(raw), &raw_len);
	mutex_unlock(&nitro_wmi_lock);
	if (ret)
		return ret;

	for (i = 0; i < raw_len && len < PAGE_SIZE - 8; i++)
		len += sysfs_emit_at(buf, len, "%s%02x", i ? " " : "", raw[i]);
	len += sysfs_emit_at(buf, len, "\n");
	return len;
}
static DEVICE_ATTR_RO(kb_hw_state);

static ssize_t kb_backlight_timeout_show(struct device *dev,
					 struct device_attribute *attr, char *buf)
{
	u32 arg;
	u64 res = 0;
	int ret;

	mutex_lock(&nitro_wmi_lock);
	ret = nitro_detect_bk_hotkey_locked();
	if (!ret) {
		arg = 1U | ((u32)cur_bk_hotkey_num << 8) | 0x80000U;
		ret = nitro_eval_u64(g_apge_wdev, NITRO_MID_APGE_GET_FUNCTION,
				     &arg, sizeof(arg), &res);
	}
	mutex_unlock(&nitro_wmi_lock);
	if (ret)
		return ret;
	if ((res & 0xffULL) != 0)
		return -EIO;

	return sysfs_emit(buf, "%d\n", (((res >> 40) & 0xffULL) == 30) ? 1 : 0);
}

static ssize_t kb_backlight_timeout_store(struct device *dev,
					  struct device_attribute *attr,
					  const char *buf, size_t count)
{
	bool en;
	u32 get_arg;
	u64 get_res = 0;
	u64 brightness = 100ULL;
	u64 set_arg;
	u64 set_res = 0;
	int ret = kstrtobool(buf, &en);

	if (ret)
		return ret;

	mutex_lock(&nitro_wmi_lock);
	ret = nitro_detect_bk_hotkey_locked();
	if (ret) {
		mutex_unlock(&nitro_wmi_lock);
		return ret;
	}
	get_arg = 1U | ((u32)cur_bk_hotkey_num << 8) | 0x80000U;
	if (nitro_eval_u64(g_apge_wdev, NITRO_MID_APGE_GET_FUNCTION,
			   &get_arg, sizeof(get_arg), &get_res) == 0 &&
	    (get_res & 0xffULL) == 0) {
		brightness = (get_res >> 32) & 0xffULL;
	}
	set_arg = 2ULL | ((u64)cur_bk_hotkey_num << 8) | 0x80000ULL |
		  (brightness << 32) | (en ? (30ULL << 40) : 0ULL);
	ret = nitro_eval_u64(g_apge_wdev, NITRO_MID_APGE_SET_FUNCTION,
			     &set_arg, sizeof(set_arg), &set_res);
	mutex_unlock(&nitro_wmi_lock);
	if (ret)
		return ret;
	return ((set_res & 0xffULL) == 0) ? count : -EIO;
}
static DEVICE_ATTR_RW(kb_backlight_timeout);

static int nitro_set_zone_rgb(u8 zone, u8 r, u8 g, u8 b)
{
	u32 payload;
	u64 res = 0;
	int ret;

	if (zone < 1 || zone > 4)
		return -EINVAL;

	/* bios.mof declares SetGamingRgbKb([in] uint32 gmInput, [out] uint64 gmOutput) */
	payload = (1U << (zone - 1)) | ((u32)r << 8) | ((u32)g << 16) | ((u32)b << 24);
	mutex_lock(&nitro_wmi_lock);
	ret = nitro_eval_u64(g_gaming_wdev, NITRO_MID_SET_GAMING_RGB_KB,
			     &payload, sizeof(payload), &res);
	if (!ret && (res & 0xffULL) == 0) {
		cur_kb_is_dynamic = false;
		cur_kb_zones[zone - 1][0] = r;
		cur_kb_zones[zone - 1][1] = g;
		cur_kb_zones[zone - 1][2] = b;
	}
	mutex_unlock(&nitro_wmi_lock);
	if (ret)
		return ret;
	return ((res & 0xffULL) == 0) ? 0 : -EIO;
}

static ssize_t kb_zone_color_store(struct device *dev, struct device_attribute *attr,
				   const char *buf, size_t count)
{
	unsigned int z, r, g, b;
	int ret;

	if (sscanf(buf, "%u %u %u %u", &z, &r, &g, &b) != 4)
		return -EINVAL;
	if (z < 1 || z > 4 || r > 255 || g > 255 || b > 255)
		return -EINVAL;

	ret = nitro_set_zone_rgb((u8)z, (u8)r, (u8)g, (u8)b);
	return ret ? ret : count;
}
static DEVICE_ATTR_WO(kb_zone_color);

static ssize_t kb_all_zones_store(struct device *dev, struct device_attribute *attr,
				  const char *buf, size_t count)
{
	unsigned int r[4], g[4], b[4];
	int i, ret;

	if (sscanf(buf, "%u,%u,%u %u,%u,%u %u,%u,%u %u,%u,%u",
		   &r[0], &g[0], &b[0], &r[1], &g[1], &b[1],
		   &r[2], &g[2], &b[2], &r[3], &g[3], &b[3]) != 12)
		return -EINVAL;

	for (i = 0; i < 4; i++) {
		if (r[i] > 255 || g[i] > 255 || b[i] > 255)
			return -EINVAL;
		ret = nitro_set_zone_rgb((u8)(i + 1), (u8)r[i], (u8)g[i], (u8)b[i]);
		if (ret)
			return ret;
	}
	return count;
}
static DEVICE_ATTR_WO(kb_all_zones);

static ssize_t kb_zone_enable_store(struct device *dev, struct device_attribute *attr,
				    const char *buf, size_t count)
{
	int z1, z2, z3, z4;
	u64 payload;
	u64 res = 0;
	u32 mid;
	int ret;

	if (sscanf(buf, "%d %d %d %d", &z1, &z2, &z3, &z4) != 4)
		return -EINVAL;

	payload = 8ULL |
		  (z1 ? (1ULL << 40) : 0ULL) |
		  (z2 ? (1ULL << 41) : 0ULL) |
		  (z3 ? (1ULL << 42) : 0ULL) |
		  (z4 ? (1ULL << 43) : 0ULL);

	/* PSSvc kSvcCmdWMISetGamingLEDBehavior invokes SetGamingLED (WmiMethodId 2) */
	mid = NITRO_MID_SET_GAMING_LED ? NITRO_MID_SET_GAMING_LED
				       : NITRO_MID_SET_GAMING_LED_BEHAVIOR;
	mutex_lock(&nitro_wmi_lock);
	ret = nitro_eval_u64(g_gaming_wdev, mid,
			     &payload, sizeof(payload), &res);
	if (!ret && (res & 0xffULL) == 0) {
		cur_kb_is_dynamic = false;
		cur_kb_zone_en[0] = z1 ? 1 : 0;
		cur_kb_zone_en[1] = z2 ? 1 : 0;
		cur_kb_zone_en[2] = z3 ? 1 : 0;
		cur_kb_zone_en[3] = z4 ? 1 : 0;
	}
	mutex_unlock(&nitro_wmi_lock);
	if (ret)
		return ret;
	return ((res & 0xffULL) == 0) ? count : -EIO;
}
static DEVICE_ATTR_WO(kb_zone_enable);

static int nitro_set_kb_backlight_u64_locked(u64 val)
{
	u8 buf16[16] = { 0 };
	u64 res = 0;
	int i, ret;

	for (i = 0; i < 8; i++)
		buf16[i] = (u8)((val >> (i * 8)) & 0xffULL);

	ret = nitro_eval_u64(g_gaming_wdev, NITRO_MID_SET_GAMING_KB_BACKLIGHT,
			     buf16, sizeof(buf16), &res);
	if (ret)
		return ret;
	return ((res & 0xffULL) == 0) ? 0 : -EIO;
}

static void nitro_probe_kb_hw_tracks_locked(u8 expected_br)
{
	u8 raw[32] = { 0 };
	size_t raw_len = 0;

	if (hw_kb_tracks != -1 || NITRO_MID_GET_GAMING_KB_BACKLIGHT == 0)
		return;

	if (nitro_eval_buf(g_gaming_wdev, NITRO_MID_GET_GAMING_KB_BACKLIGHT,
			   NULL, 0, raw, sizeof(raw), &raw_len) == 0 &&
	    raw_len >= 4 && raw[0] == 0) {
		hw_kb_tracks = (raw[3] == expected_br) ? 1 : 0;
	} else {
		hw_kb_tracks = 0;
	}
}

static int nitro_snap_kb_brightness(int val)
{
	int clamped = clamp(val, 0, 100);

	return ((clamped + 12) / 25) * 25;
}

static void nitro_sync_kb_brightness_from_hw_locked(void)
{
	u8 raw[32] = { 0 };
	size_t raw_len = 0;

	if (NITRO_MID_GET_GAMING_KB_BACKLIGHT == 0)
		return;

	if (nitro_eval_buf(g_gaming_wdev, NITRO_MID_GET_GAMING_KB_BACKLIGHT,
			   NULL, 0, raw, sizeof(raw), &raw_len) == 0 &&
	    raw_len >= 4 && raw[0] == 0 &&
	    (raw[3] == 0 || raw[3] == 25 || raw[3] == 50 ||
	     raw[3] == 75 || raw[3] == 100)) {
		cur_kb_brightness = raw[3];
	}
}

static int nitro_apply_kb_brightness_locked(u8 brightness)
{
	u64 payload;
	int ret;

	if (cur_kb_is_dynamic) {
		payload = (cur_kb_effect_payload & ~(0xffULL << 16)) |
			  ((u64)brightness << 16);
		ret = nitro_set_kb_backlight_u64_locked(payload);
		if (!ret)
			cur_kb_effect_payload = payload;
	} else {
		ret = nitro_set_kb_backlight_u64_locked((u64)brightness << 16);
	}
	if (!ret) {
		cur_kb_brightness = brightness;
		nitro_probe_kb_hw_tracks_locked(brightness);
	}
	return ret;
}

/*
 * Passively watch i8042 keyboard scancodes for Fn+F10 (E0 6F) / Fn+F9 (E0 70).
 * EC hardware steps the PWM backlight itself on these keys without updating
 * BIOS WMI GetGamingKBBacklight or the 30s-timeout resume level, so we mirror
 * each press via SetGamingKBBacklight to keep BIOS/resume and UI in sync.
 */
static DEFINE_SPINLOCK(kb_hotkey_lock);
static bool kb_e0_prefix;
static int kb_hotkey_pending_steps;
static bool kb_i8042_installed;

static void nitro_kb_hotkey_work_fn(struct work_struct *work)
{
	unsigned long flags;
	int steps;
	int cur;
	int next;

	spin_lock_irqsave(&kb_hotkey_lock, flags);
	steps = kb_hotkey_pending_steps;
	kb_hotkey_pending_steps = 0;
	spin_unlock_irqrestore(&kb_hotkey_lock, flags);

	if (steps == 0)
		return;

	mutex_lock(&nitro_wmi_lock);
	if (!g_gaming_wdev) {
		mutex_unlock(&nitro_wmi_lock);
		return;
	}
	if (hw_kb_tracks != 0)
		nitro_sync_kb_brightness_from_hw_locked();

	cur = nitro_snap_kb_brightness(cur_kb_brightness);
	next = clamp(cur + steps * 25, 0, 100);
	nitro_apply_kb_brightness_locked((u8)next);
	mutex_unlock(&nitro_wmi_lock);
}

static DECLARE_WORK(kb_hotkey_work, nitro_kb_hotkey_work_fn);

static bool nitro_i8042_filter(unsigned char data, unsigned char str,
			       struct serio *serio, void *context)
{
	unsigned long flags;
	bool queue = false;

	if (str & I8042_STR_AUXDATA)
		return false;

	spin_lock_irqsave(&kb_hotkey_lock, flags);
	if (data == 0xe0) {
		kb_e0_prefix = true;
	} else {
		if (kb_e0_prefix) {
			if (data == 0x6f) {
				kb_hotkey_pending_steps++;
				queue = true;
			} else if (data == 0x70) {
				kb_hotkey_pending_steps--;
				queue = true;
			}
		}
		kb_e0_prefix = false;
	}
	spin_unlock_irqrestore(&kb_hotkey_lock, flags);

	if (queue)
		schedule_work(&kb_hotkey_work);

	return false;
}

static ssize_t kb_effect_store(struct device *dev, struct device_attribute *attr,
			       const char *buf, size_t count)
{
	unsigned int mode, speed, brightness, dir, r, g, b;
	u64 payload;
	u64 dir_flag;
	int ret;

	/* mode: 0=brightness-only, 1=breathing, 2=neon, 3=wave, 4=zoom, 5=shifting */
	if (sscanf(buf, "%u %u %u %u %u %u %u",
		   &mode, &speed, &brightness, &dir, &r, &g, &b) != 7)
		return -EINVAL;
	if (mode > 5 || speed > 255 || brightness > 100 || dir > 15 ||
	    r > 255 || g > 255 || b > 255)
		return -EINVAL;

	dir_flag = (mode == 3) ? (1ULL << 27) : 0ULL;
	payload = (u64)mode |
		  ((u64)speed << 8) |
		  ((u64)brightness << 16) |
		  dir_flag |
		  ((u64)dir << 32) |
		  ((u64)r << 40) |
		  ((u64)g << 48) |
		  ((u64)b << 56);

	mutex_lock(&nitro_wmi_lock);
	ret = nitro_set_kb_backlight_u64_locked(payload);
	if (!ret) {
		cur_kb_brightness = (u8)brightness;
		cur_kb_is_dynamic = (mode != 0);
		if (cur_kb_is_dynamic)
			cur_kb_effect_payload = payload;
		nitro_probe_kb_hw_tracks_locked((u8)brightness);
	}
	mutex_unlock(&nitro_wmi_lock);
	return ret ? ret : count;
}
static DEVICE_ATTR_WO(kb_effect);

static ssize_t kb_brightness_show(struct device *dev,
				  struct device_attribute *attr, char *buf)
{
	u8 val;

	mutex_lock(&nitro_wmi_lock);
	if (hw_kb_tracks != 0)
		nitro_sync_kb_brightness_from_hw_locked();
	val = cur_kb_brightness;
	mutex_unlock(&nitro_wmi_lock);

	return sysfs_emit(buf, "%u\n", val);
}

static ssize_t kb_brightness_store(struct device *dev, struct device_attribute *attr,
				   const char *buf, size_t count)
{
	u8 brightness;
	int ret = kstrtou8(buf, 10, &brightness);

	if (ret || brightness > 100)
		return -EINVAL;

	mutex_lock(&nitro_wmi_lock);
	ret = nitro_apply_kb_brightness_locked(brightness);
	mutex_unlock(&nitro_wmi_lock);
	return ret ? ret : count;
}
static DEVICE_ATTR_RW(kb_brightness);

static ssize_t kb_rgb_state_show(struct device *dev,
				  struct device_attribute *attr, char *buf)
{
	bool dyn;
	u64 eff_p;
	u8 z[4][3];
	u8 en[4];

	mutex_lock(&nitro_wmi_lock);
	dyn = cur_kb_is_dynamic;
	eff_p = cur_kb_effect_payload;
	memcpy(z, cur_kb_zones, sizeof(z));
	memcpy(en, cur_kb_zone_en, sizeof(en));
	mutex_unlock(&nitro_wmi_lock);

	return sysfs_emit(
		buf,
		"mode=%s en=%u,%u,%u,%u zones=%u,%u,%u;%u,%u,%u;%u,%u,%u;%u,%u,%u eff=%u spd=%u dir=%u dyn=%u,%u,%u\n",
		dyn ? "dynamic" : "static",
		en[0], en[1], en[2], en[3],
		z[0][0], z[0][1], z[0][2],
		z[1][0], z[1][1], z[1][2],
		z[2][0], z[2][1], z[2][2],
		z[3][0], z[3][1], z[3][2],
		(unsigned int)(eff_p & 0xffULL),
		(unsigned int)((eff_p >> 8) & 0xffULL),
		(unsigned int)((eff_p >> 32) & 0xfULL),
		(unsigned int)((eff_p >> 40) & 0xffULL),
		(unsigned int)((eff_p >> 48) & 0xffULL),
		(unsigned int)((eff_p >> 56) & 0xffULL));
}
static DEVICE_ATTR_RO(kb_rgb_state);

static struct attribute *nitro_attrs[] = {
	&dev_attr_bmof_verified.attr,
	&dev_attr_cpu_temp.attr,
	&dev_attr_gpu_temp.attr,
	&dev_attr_sys_temp.attr,
	&dev_attr_cpu_fan_rpm.attr,
	&dev_attr_gpu_fan_rpm.attr,
	&dev_attr_fan_mode.attr,
	&dev_attr_fan_speed_cpu.attr,
	&dev_attr_fan_speed_gpu.attr,
	&dev_attr_coolboost.attr,
	&dev_attr_lcd_overdrive.attr,
	&dev_attr_kb_backlight_timeout.attr,
	&dev_attr_apge_bk_probe.attr,
	&dev_attr_kb_hw_state.attr,
	&dev_attr_kb_rgb_state.attr,
	&dev_attr_kb_zone_color.attr,
	&dev_attr_kb_all_zones.attr,
	&dev_attr_kb_zone_enable.attr,
	&dev_attr_kb_effect.attr,
	&dev_attr_kb_brightness.attr,
	NULL,
};

static const struct attribute_group nitro_attr_group = {
	.attrs = nitro_attrs,
};

/* ---------------- WMI driver bind/unbind ---------------- */

static int nitro_wmi_probe(struct wmi_device *wdev, const void *context)
{
	enum nitro_wmi_role role = (enum nitro_wmi_role)(uintptr_t)context;
	struct device *hwmon_dev;
	int ret;

	if (role == NITRO_ROLE_APGE_ACTION) {
		mutex_lock(&nitro_wmi_lock);
		g_apge_wdev = wdev;
		mutex_unlock(&nitro_wmi_lock);
		dev_info(&wdev->dev, "Bound APGeAction WMI device\n");
		return 0;
	}

	if (role == NITRO_ROLE_GAMING_FUNC) {
		unsigned long flags;

		mutex_lock(&nitro_wmi_lock);
		g_gaming_wdev = wdev;
		nitro_sync_kb_brightness_from_hw_locked();
		mutex_unlock(&nitro_wmi_lock);

		ret = sysfs_create_group(&wdev->dev.kobj, &nitro_attr_group);
		if (ret) {
			mutex_lock(&nitro_wmi_lock);
			if (g_gaming_wdev == wdev)
				g_gaming_wdev = NULL;
			mutex_unlock(&nitro_wmi_lock);
			return ret;
		}

		spin_lock_irqsave(&kb_hotkey_lock, flags);
		kb_e0_prefix = false;
		kb_hotkey_pending_steps = 0;
		spin_unlock_irqrestore(&kb_hotkey_lock, flags);

		if (i8042_install_filter(nitro_i8042_filter, NULL) == 0) {
			mutex_lock(&nitro_wmi_lock);
			kb_i8042_installed = true;
			mutex_unlock(&nitro_wmi_lock);
		} else {
			dev_warn(&wdev->dev, "Failed to install i8042 backlight hotkey filter\n");
		}

		hwmon_dev = devm_hwmon_device_register_with_info(&wdev->dev,
								 "nitrosense",
								 NULL,
								 &nitro_hwmon_chip_info,
								 NULL);
		if (IS_ERR(hwmon_dev))
			dev_warn(&wdev->dev, "hwmon registration failed (%ld)\n",
				 PTR_ERR(hwmon_dev));

		dev_info(&wdev->dev,
			 "Bound AcerGamingFunction WMI device (bmof_verified=%d)\n",
			 NITRO_BMOF_VERIFIED);
		return 0;
	}

	return -ENODEV;
}

static void nitro_wmi_remove(struct wmi_device *wdev)
{
	bool remove_sysfs = false;
	bool remove_filter = false;
	u64 auto_payload = 0x00410009ULL;
	u64 dummy = 0;

	mutex_lock(&nitro_wmi_lock);
	if (wdev == g_gaming_wdev) {
		if (strcmp(cur_fan_mode, "auto") != 0)
			nitro_eval_u64(g_gaming_wdev, NITRO_MID_SET_GAMING_FAN_BEHAVIOR,
				       &auto_payload, sizeof(auto_payload), &dummy);
		g_gaming_wdev = NULL;
		remove_sysfs = true;
		remove_filter = kb_i8042_installed;
		kb_i8042_installed = false;
	} else if (wdev == g_apge_wdev) {
		g_apge_wdev = NULL;
	}
	mutex_unlock(&nitro_wmi_lock);

	if (remove_filter) {
		i8042_remove_filter(nitro_i8042_filter);
		cancel_work_sync(&kb_hotkey_work);
	}

	/* Drop nitro_wmi_lock before sysfs_remove_group to avoid kernfs ABBA deadlock */
	if (remove_sysfs)
		sysfs_remove_group(&wdev->dev.kobj, &nitro_attr_group);
}

static const struct wmi_device_id nitro_wmi_id_table[] = {
	{ NITRO_GUID_GAMING_FUNC, (const void *)NITRO_ROLE_GAMING_FUNC },
	{ NITRO_GUID_APGE_ACTION, (const void *)NITRO_ROLE_APGE_ACTION },
	{ }
};
MODULE_DEVICE_TABLE(wmi, nitro_wmi_id_table);

static struct wmi_driver nitro_wmi_driver = {
	.driver = {
		.name = DRV_NAME,
	},
	.id_table = nitro_wmi_id_table,
	.no_singleton = true,
	.probe = nitro_wmi_probe,
	.remove = nitro_wmi_remove,
};

module_wmi_driver(nitro_wmi_driver);

MODULE_AUTHOR("Generated from NitroSense v3.1 RE");
MODULE_DESCRIPTION("Acer NitroSense WMI Driver for Nitro AN515-44");
MODULE_LICENSE("GPL");
