#!/usr/bin/env python3
"""
nitrosense_ctl.py - Linux CLI & hardware backend for Acer Nitro AN515-44.

Interacts with the nitrosense_wmi kernel driver sysfs interface under
/sys/bus/wmi/devices/7A4DDFE7-5B5D-40B4-8595-4408E0CC7F56/ and also reads
standard Linux hwmon / nvidia-smi telemetry.
"""

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

WMI_SYSFS = Path("/sys/bus/wmi/devices/7A4DDFE7-5B5D-40B4-8595-4408E0CC7F56")

EFFECT_MODES = {
    "breathing": 1,
    "neon": 2,
    "wave": 3,
    "zoom": 4,
    "shifting": 5,
}

DIRECTIONS = {
    "na": 0,
    "left": 1,
    "right": 2,
    "up": 3,
    "down": 4,
    "rotate_left": 5,
    "rotate_right": 6,
}


def parse_hex_rgb(val: str) -> tuple[int, int, int]:
    s = val.strip().lstrip("#")
    if len(s) != 6:
        raise ValueError(f"Expected 6-digit hex color (e.g. #FF0000), got {val!r}")
    return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)


def driver_loaded() -> bool:
    return (WMI_SYSFS / "fan_mode").exists()


def read_sysfs(attr: str) -> str | None:
    p = WMI_SYSFS / attr
    if not p.exists():
        return None
    try:
        return p.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def write_sysfs(attr: str, value: str) -> None:
    p = WMI_SYSFS / attr
    if not p.exists():
        raise RuntimeError(
            f"Sysfs attribute {p} not found. Load nitrosense_wmi first (sudo ./install.sh)."
        )
    try:
        p.write_text(value + "\n", encoding="utf-8")
    except PermissionError as exc:
        raise RuntimeError(
            f"Permission denied writing {p}. Install udev rules (sudo ./install.sh) or run with sudo."
        ) from exc
    except OSError as exc:
        raise RuntimeError(f"Failed writing {value!r} to {p}: {exc}") from exc


def read_linux_hwmon() -> dict:
    info: dict[str, object] = {}
    for name_path in sorted(glob.glob("/sys/class/hwmon/hwmon*/name")):
        hw_dir = Path(name_path).parent
        name = Path(name_path).read_text(encoding="utf-8").strip()
        if name == "k10temp":
            t1 = hw_dir / "temp1_input"
            if t1.exists():
                info["cpu_temp_k10_c"] = round(int(t1.read_text().strip()) / 1000.0, 1)
        elif name == "amdgpu":
            t1 = hw_dir / "temp1_input"
            if t1.exists():
                info["igpu_temp_amdgpu_c"] = round(int(t1.read_text().strip()) / 1000.0, 1)
        elif name == "nitrosense":
            for lbl_f in sorted(hw_dir.glob("*_label")):
                base = lbl_f.name.replace("_label", "_input")
                inp_f = hw_dir / base
                if inp_f.exists():
                    lbl = lbl_f.read_text().strip()
                    val = int(inp_f.read_text().strip())
                    if base.startswith("temp"):
                        info[f"wmi_{lbl.lower()}_c"] = round(val / 1000.0, 1)
                    else:
                        info[f"wmi_{lbl.lower().replace(' ', '_')}"] = val

    if shutil.which("nvidia-smi"):
        try:
            out = subprocess.check_output(
                [
                    "nvidia-smi",
                    "--query-gpu=name,temperature.gpu,utilization.gpu,clocks.current.graphics",
                    "--format=csv,noheader,nounits",
                ],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2,
            ).strip()
            if out:
                parts = [x.strip() for x in out.splitlines()[0].split(",")]
                if len(parts) >= 4:
                    info["dgpu_name"] = parts[0]
                    info["dgpu_temp_c"] = int(parts[1])
                    info["dgpu_util_pct"] = int(parts[2])
                    info["dgpu_clock_mhz"] = int(parts[3])
        except Exception:
            pass

    prof = read_power_profile()
    if prof:
        info["power_profile"] = prof

    return info


def get_status() -> dict:
    status = {
        "driver_loaded": driver_loaded(),
        "bmof_verified": read_sysfs("bmof_verified"),
        "fan_mode": read_sysfs("fan_mode"),
        "fan_speed_cpu_pct": read_sysfs("fan_speed_cpu"),
        "fan_speed_gpu_pct": read_sysfs("fan_speed_gpu"),
        "cpu_temp_wmi_c": read_sysfs("cpu_temp"),
        "gpu_temp_wmi_c": read_sysfs("gpu_temp"),
        "sys_temp_wmi_c": read_sysfs("sys_temp"),
        "cpu_fan_rpm": read_sysfs("cpu_fan_rpm"),
        "gpu_fan_rpm": read_sysfs("gpu_fan_rpm"),
        "coolboost": read_sysfs("coolboost"),
        "lcd_overdrive": read_sysfs("lcd_overdrive"),
        "kb_backlight_timeout": read_sysfs("kb_backlight_timeout"),
        "kb_brightness": read_sysfs("kb_brightness"),
        "linux_sensors": read_linux_hwmon(),
    }
    return status


def set_fan_mode(mode: str, cpu_pct: int | None = None, gpu_pct: int | None = None,
                 cpu_auto: bool | None = None, gpu_auto: bool | None = None) -> None:
    if cpu_auto is not None or gpu_auto is not None:
        ca = 1 if (cpu_auto if cpu_auto is not None else False) else 0
        ga = 1 if (gpu_auto if gpu_auto is not None else False) else 0
        write_sysfs("fan_mode", f"cpu_auto:{ca} gpu_auto:{ga}")
    else:
        write_sysfs("fan_mode", mode)

    if mode == "custom" or cpu_pct is not None or gpu_pct is not None:
        if cpu_pct is not None:
            write_sysfs("fan_speed_cpu", str(cpu_pct))
        if gpu_pct is not None:
            write_sysfs("fan_speed_gpu", str(gpu_pct))


def snap_kb_brightness(pct: int) -> int:
    """Snap to Acer EC/NitroSense 5 discrete levels: 0, 25, 50, 75, 100."""
    clamped = max(0, min(100, int(pct)))
    return int(round(clamped / 25.0) * 25)


def is_persistent_install() -> bool:
    return Path("/etc/modules-load.d/nitrosense_wmi.conf").exists()


def user_state_path() -> Path:
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user and sudo_user != "root":
        try:
            import pwd
            home = Path(pwd.getpwnam(sudo_user).pw_dir)
        except Exception:
            home = Path.home()
    else:
        home = Path.home()
    return home / ".config" / "nitrosense-linux" / "state.json"


def default_rgb_ui_state() -> dict:
    return {
        "rgb_mode": "static",
        "zones": [[255, 0, 0], [255, 0, 0], [255, 0, 0], [255, 0, 0]],
        "zone_enabled": [1, 1, 1, 1],
        "effect": "breathing",
        "speed": 5,
        "direction": "left",
        "dyn_color": [255, 0, 0],
        "use_fahrenheit": False,
    }


def load_saved_state() -> dict:
    p = user_state_path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(updates: dict) -> None:
    p = user_state_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        cur = load_saved_state()
        cur.update(updates)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cur, indent=2) + "\n", encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


def read_kb_rgb_state_sysfs() -> dict | None:
    raw = read_sysfs("kb_rgb_state")
    if not raw:
        return None
    kv: dict[str, str] = {}
    for tok in raw.split():
        if "=" in tok:
            k, v = tok.split("=", 1)
            kv[k] = v
    res: dict[str, object] = {}
    if kv.get("mode") in ("static", "dynamic"):
        res["rgb_mode"] = kv["mode"]
    if "en" in kv:
        parts = [int(x) for x in kv["en"].split(",") if x.isdigit()]
        if len(parts) == 4:
            res["zone_enabled"] = [1 if x else 0 for x in parts]
    if "zones" in kv:
        zlist = []
        for ztok in kv["zones"].split(";"):
            rgb = [int(x) for x in ztok.split(",") if x.isdigit()]
            if len(rgb) == 3:
                zlist.append([max(0, min(255, c)) for c in rgb])
        if len(zlist) == 4:
            res["zones"] = zlist
    if "eff" in kv and kv["eff"].isdigit():
        eff_num = int(kv["eff"])
        for name, code in EFFECT_MODES.items():
            if code == eff_num:
                res["effect"] = name
                break
    if "spd" in kv and kv["spd"].isdigit():
        res["speed"] = max(1, min(9, int(kv["spd"])))
    if "dir" in kv and kv["dir"].isdigit():
        dir_num = int(kv["dir"])
        for name, code in DIRECTIONS.items():
            if code == dir_num and name != "na":
                res["direction"] = name
                break
    if "dyn" in kv:
        drgb = [int(x) for x in kv["dyn"].split(",") if x.isdigit()]
        if len(drgb) == 3 and any(drgb):
            res["dyn_color"] = [max(0, min(255, c)) for c in drgb]
    return res


def get_rgb_ui_state() -> dict:
    st = default_rgb_ui_state()
    saved = load_saved_state()
    if saved:
        for k in st:
            if k in saved:
                st[k] = saved[k]
        return st
    hw = read_kb_rgb_state_sysfs()
    if hw:
        st.update(hw)
    return st


def set_rgb_static(zones: list[tuple[int, int, int]],
                   enabled: tuple[int, int, int, int] = (1, 1, 1, 1),
                   brightness: int | None = None) -> None:
    if len(zones) != 4:
        raise ValueError("Expected 4 RGB tuples for zones 1..4")
    # Match PSAdminAgent.exe sequence: SetGamingKBBacklight(mode=0) -> SetGamingLED -> SetGamingRgbKb
    if brightness is not None:
        write_sysfs("kb_effect", f"0 0 {snap_kb_brightness(brightness)} 0 0 0 0")
    write_sysfs("kb_zone_enable", f"{enabled[0]} {enabled[1]} {enabled[2]} {enabled[3]}")
    payload = " ".join(f"{r},{g},{b}" for r, g, b in zones)
    write_sysfs("kb_all_zones", payload)
    save_state({
        "rgb_mode": "static",
        "zones": [[int(r), int(g), int(b)] for r, g, b in zones],
        "zone_enabled": [1 if x else 0 for x in enabled],
    })


def set_rgb_effect(mode_name: str, speed: int = 5, brightness: int = 100,
                   direction: str = "left", color: tuple[int, int, int] = (255, 0, 0)) -> None:
    m = EFFECT_MODES[mode_name]
    d = DIRECTIONS[direction] if mode_name in ("wave", "zoom") else 0
    if mode_name == "neon":
        r, g, b = 0, 0, 0
    else:
        r, g, b = color
    br = snap_kb_brightness(brightness)
    write_sysfs("kb_effect", f"{m} {speed} {br} {d} {r} {g} {b}")
    updates: dict[str, object] = {
        "rgb_mode": "dynamic",
        "effect": mode_name,
        "speed": int(speed),
        "direction": direction,
    }
    if mode_name != "neon":
        updates["dyn_color"] = [int(color[0]), int(color[1]), int(color[2])]
    save_state(updates)


def restore_safe_defaults() -> None:
    """Reset hardware controls to safe Acer Nitro defaults (useful during testing)."""
    if not driver_loaded():
        return
    try:
        set_fan_mode("auto")
    except Exception:
        pass
    for attr in ("coolboost", "lcd_overdrive"):
        if read_sysfs(attr) in ("0", "1"):
            try:
                write_sysfs(attr, "0")
            except Exception:
                pass
    try:
        set_rgb_static([(255, 0, 0)] * 4, (1, 1, 1, 1), 100)
    except Exception:
        pass


_SYS76_MAP = {
    "power-saver": "battery",
    "balanced": "balanced",
    "performance": "performance",
}


def read_power_profile() -> str | None:
    if shutil.which("system76-power"):
        try:
            out = subprocess.check_output(
                ["system76-power", "profile"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2,
            ).lower()
            if "battery" in out:
                return "power-saver"
            if "performance" in out:
                return "performance"
            if "balanced" in out:
                return "balanced"
        except Exception:
            pass

    if shutil.which("powerprofilesctl"):
        try:
            return subprocess.check_output(
                ["powerprofilesctl", "get"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2,
            ).strip()
        except Exception:
            pass

    pp_path = Path("/sys/firmware/acpi/platform_profile")
    if pp_path.exists():
        try:
            val = pp_path.read_text(encoding="utf-8").strip()
            return "power-saver" if val == "low-power" else val
        except OSError:
            pass
    return None


def set_power_profile(profile: str) -> None:
    if profile not in _SYS76_MAP:
        raise ValueError(f"Unknown power profile: {profile!r}")

    if shutil.which("system76-power"):
        proc = subprocess.run(
            ["system76-power", "profile", _SYS76_MAP[profile]],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            return
        err_txt = (proc.stderr or proc.stdout or "").strip()
        # system76-power applies the profile, CPU governor, and panel brightness
        # first, then exits non-zero if a non-critical device (e.g. host0 SCSI
        # ALPM) returns EOPNOTSUPP.
        if (
            read_power_profile() == profile
            and (
                "scsi host" in err_txt.lower()
                or "operation not supported" in err_txt.lower()
            )
        ):
            return
        raise RuntimeError(err_txt or f"system76-power exited with {proc.returncode}")
    if shutil.which("powerprofilesctl"):
        subprocess.check_call(["powerprofilesctl", "set", profile])
        return
    pp_path = Path("/sys/firmware/acpi/platform_profile")
    if pp_path.exists():
        val = "low-power" if profile == "power-saver" else profile
        pp_path.write_text(val + "\n", encoding="utf-8")
        return
    raise RuntimeError(
        "No supported power backend found (checked system76-power, powerprofilesctl, ACPI platform_profile)."
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="NitroSense Linux CLI for Acer Nitro AN515-44"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status", help="Show temperatures, fan RPMs, and settings")
    p_st.add_argument("--json", action="store_true", help="Output JSON")

    p_fan = sub.add_parser("fan", help="Control fan mode and custom fan speeds")
    p_fan.add_argument("mode", choices=["auto", "max", "custom"])
    p_fan.add_argument("--cpu", type=int, metavar="0-100", help="CPU fan % (custom mode)")
    p_fan.add_argument("--gpu", type=int, metavar="0-100", help="GPU fan % (custom mode)")
    p_fan.add_argument("--cpu-auto", type=int, choices=[0, 1], help="Per-fan CPU auto (1) or manual (0)")
    p_fan.add_argument("--gpu-auto", type=int, choices=[0, 1], help="Per-fan GPU auto (1) or manual (0)")

    p_cb = sub.add_parser("coolboost", help="Toggle CoolBoost")
    p_cb.add_argument("state", choices=["on", "off"])

    p_od = sub.add_parser("overdrive", help="Toggle LCD Overdrive")
    p_od.add_argument("state", choices=["on", "off"])

    p_kt = sub.add_parser("kb-timeout", help="Toggle 30s keyboard backlight timeout")
    p_kt.add_argument("state", choices=["on", "off"])

    p_rgb = sub.add_parser("rgb", help="Control 4-zone RGB keyboard lighting")
    rgb_sub = p_rgb.add_subparsers(dest="rgb_cmd", required=True)

    p_rs = rgb_sub.add_parser("static", help="Set static 4-zone colors")
    p_rs.add_argument("colors", nargs="+", help="1 color (all zones) or 4 colors (#RRGGBB)")
    p_rs.add_argument("--enable", nargs=4, type=int, choices=[0, 1], default=[1, 1, 1, 1],
                      help="Enable flags for zones 1..4 (e.g. 1 1 1 1)")
    p_rs.add_argument("--brightness", type=int, default=100, help="0-100")

    p_re = rgb_sub.add_parser("effect", help="Set dynamic lighting effect")
    p_re.add_argument("effect", choices=sorted(EFFECT_MODES.keys()))
    p_re.add_argument("--speed", type=int, default=5, help="Effect speed (0-9)")
    p_re.add_argument("--brightness", type=int, default=100, help="0-100")
    p_re.add_argument("--direction", choices=sorted(DIRECTIONS.keys()), default="left")
    p_re.add_argument("--color", default="#FF0000", help="#RRGGBB")

    p_rb = rgb_sub.add_parser("brightness", help="Set keyboard backlight brightness (0-100)")
    p_rb.add_argument("level", type=int)

    rgb_sub.add_parser("off", help="Turn off all 4 keyboard RGB zones")

    p_pw = sub.add_parser("power", help="Set Linux power profile (system76-power / powerprofilesctl)")
    p_pw.add_argument("profile", choices=["power-saver", "balanced", "performance"])

    args = parser.parse_args()

    try:
        if args.cmd == "status":
            st = get_status()
            if args.json:
                print(json.dumps(st, indent=2))
            else:
                print("=== NitroSense Linux Status (Acer Nitro AN515-44) ===")
                print(f"Kernel driver loaded : {st['driver_loaded']} (bmof_verified={st['bmof_verified']})")
                print(f"Fan mode             : {st['fan_mode']} (CPU={st['fan_speed_cpu_pct']}%, GPU={st['fan_speed_gpu_pct']}%)")
                print(f"WMI Temps (C)        : CPU={st['cpu_temp_wmi_c']} | GPU={st['gpu_temp_wmi_c']} | Sys={st['sys_temp_wmi_c']}")
                print(f"Fan RPM              : CPU={st['cpu_fan_rpm']} | GPU={st['gpu_fan_rpm']}")
                print(f"CoolBoost            : {st['coolboost']}")
                print(f"LCD Overdrive        : {st['lcd_overdrive']}")
                print(f"KB 30s Timeout       : {st['kb_backlight_timeout']}")
                print(f"KB Brightness        : {st['kb_brightness']}")
                print(f"Linux Sensors        : {st['linux_sensors']}")
            return 0

        if args.cmd == "fan":
            ca = None if args.cpu_auto is None else bool(args.cpu_auto)
            ga = None if args.gpu_auto is None else bool(args.gpu_auto)
            set_fan_mode(args.mode, args.cpu, args.gpu, ca, ga)
        elif args.cmd == "coolboost":
            write_sysfs("coolboost", "1" if args.state == "on" else "0")
        elif args.cmd == "overdrive":
            write_sysfs("lcd_overdrive", "1" if args.state == "on" else "0")
        elif args.cmd == "kb-timeout":
            write_sysfs("kb_backlight_timeout", "1" if args.state == "on" else "0")
        elif args.cmd == "rgb":
            if args.rgb_cmd == "static":
                if len(args.colors) == 1:
                    c = parse_hex_rgb(args.colors[0])
                    zones = [c, c, c, c]
                elif len(args.colors) == 4:
                    zones = [parse_hex_rgb(x) for x in args.colors]
                else:
                    raise ValueError("Provide either 1 color or 4 colors")
                set_rgb_static(zones, tuple(args.enable), args.brightness)  # type: ignore[arg-type]
            elif args.rgb_cmd == "effect":
                set_rgb_effect(args.effect, args.speed, args.brightness, args.direction, parse_hex_rgb(args.color))
            elif args.rgb_cmd == "brightness":
                write_sysfs("kb_brightness", str(args.level))
            elif args.rgb_cmd == "off":
                write_sysfs("kb_brightness", "0")
        elif args.cmd == "power":
            set_power_profile(args.profile)

        print("OK")
        return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
