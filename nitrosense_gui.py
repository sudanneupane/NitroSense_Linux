#!/usr/bin/env python3
"""
nitrosense_gui.py - GTK 4 desktop control center for Acer Nitro AN515-44.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gtk

import nitrosense_ctl as ctl


CSS = """
window {
    background-color: #111216;
    color: #f0f1f4;
}
.card {
    background-color: #1b1d23;
    border: 1px solid #2b2e38;
    border-radius: 10px;
    padding: 14px;
}
.title-label {
    font-size: 20px;
    font-weight: 800;
    color: #ff2a38;
    letter-spacing: 0.5px;
}
.section-title {
    font-size: 14px;
    font-weight: 700;
    color: #ffffff;
}
.metric-value {
    font-size: 24px;
    font-weight: 800;
    color: #ff3342;
}
.muted {
    color: #9aa0ad;
    font-size: 12px;
}
button.suggested-action, button.toggle:checked, togglebutton:checked {
    background-color: #d91c28;
    color: #ffffff;
    border-color: #ff3b48;
}
.status-warn {
    background-color: #3a1a1d;
    border: 1px solid #8a2931;
    border-radius: 8px;
    padding: 10px;
    color: #ffd5d8;
}
"""


def rgba_to_rgb(rgba: Gdk.RGBA) -> tuple[int, int, int]:
    return (
        max(0, min(255, int(round(rgba.red * 255)))),
        max(0, min(255, int(round(rgba.green * 255)))),
        max(0, min(255, int(round(rgba.blue * 255)))),
    )


def rgb_to_rgba(r: int, g: int, b: int) -> Gdk.RGBA:
    rgba = Gdk.RGBA()
    rgba.red = r / 255.0
    rgba.green = g / 255.0
    rgba.blue = b / 255.0
    rgba.alpha = 1.0
    return rgba


class NitroSenseWindow(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application):
        super().__init__(application=app, title="NitroSense Linux — Nitro AN515-44")
        self.set_default_size(900, 680)
        self.set_icon_name("nitrosense-linux")
        self.use_fahrenheit = False
        self._suppress_signals = False
        self._last_hw_kb_brightness: int | None = None
        self._last_hw_fan_mode: str | None = None
        self._last_state_mtime: float | None = None

        provider = Gtk.CssProvider()
        provider.load_from_data(CSS.encode("utf-8"))
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        root_scroll = Gtk.ScrolledWindow()
        root_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.set_child(root_scroll)

        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        main_box.set_margin_top(16)
        main_box.set_margin_bottom(16)
        main_box.set_margin_start(16)
        main_box.set_margin_end(16)
        root_scroll.set_child(main_box)

        # Header
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        lbl_title = Gtk.Label(label="NITROSENSE LINUX", xalign=0)
        lbl_title.add_css_class("title-label")
        self.lbl_sub = Gtk.Label(label="Acer Nitro AN515-44 • Checking driver...", xalign=0)
        self.lbl_sub.add_css_class("muted")
        title_box.append(lbl_title)
        title_box.append(self.lbl_sub)
        title_box.set_hexpand(True)
        header.append(title_box)

        self.chk_reset_exit = Gtk.CheckButton(label="Reset on exit")
        self.chk_reset_exit.set_active(not ctl.is_persistent_install())
        self.chk_reset_exit.set_tooltip_text(
            "Automatically restore fans to Auto and static Red 100% backlight on window close "
            "(enabled by default in test mode, disabled after full install)."
        )
        header.append(self.chk_reset_exit)

        btn_reset = Gtk.Button(label="Reset Defaults")
        btn_reset.connect("clicked", self._on_reset_defaults)
        header.append(btn_reset)

        unit_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.btn_c = Gtk.ToggleButton(label="°C")
        self.btn_f = Gtk.ToggleButton(label="°F")
        self.btn_f.set_group(self.btn_c)
        self.btn_c.set_active(True)
        self.btn_c.connect("toggled", self._on_unit_changed, False)
        self.btn_f.connect("toggled", self._on_unit_changed, True)
        unit_box.append(self.btn_c)
        unit_box.append(self.btn_f)
        header.append(unit_box)
        main_box.append(header)

        self.banner_warn = Gtk.Label(
            label="Kernel module 'nitrosense_wmi' is not loaded (or BMOF not verified). "
                  "Hardware controls require running: sudo ./install.sh",
            wrap=True,
            xalign=0,
        )
        self.banner_warn.add_css_class("status-warn")
        main_box.append(self.banner_warn)

        self.lbl_feedback = Gtk.Label(label="", xalign=0)
        self.lbl_feedback.add_css_class("muted")
        main_box.append(self.lbl_feedback)

        # Row 1: Telemetry & Power Profile
        top_grid = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        top_grid.set_homogeneous(True)
        main_box.append(top_grid)

        self.lbl_cpu_temp, self.lbl_cpu_rpm, self.lbl_cpu_sub = self._make_metric_card(
            top_grid, "CPU"
        )
        self.lbl_gpu_temp, self.lbl_gpu_rpm, self.lbl_gpu_sub = self._make_metric_card(
            top_grid, "GPU"
        )

        # Power card
        pwr_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        pwr_card.add_css_class("card")
        pwr_title = Gtk.Label(label="Power Plan", xalign=0)
        pwr_title.add_css_class("section-title")
        pwr_card.append(pwr_title)

        self.pwr_buttons: dict[str, Gtk.ToggleButton] = {}
        grp = None
        for prof, label in [
            ("power-saver", "Power Saver"),
            ("balanced", "Balanced"),
            ("performance", "High-Performance"),
        ]:
            btn = Gtk.ToggleButton(label=label)
            if grp is None:
                grp = btn
            else:
                btn.set_group(grp)
            btn.connect("toggled", self._on_power_toggled, prof)
            pwr_card.append(btn)
            self.pwr_buttons[prof] = btn
        top_grid.append(pwr_card)

        # Row 2: Fan Control
        fan_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        fan_card.add_css_class("card")
        fan_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        fan_lbl = Gtk.Label(label="Fan Control", xalign=0)
        fan_lbl.add_css_class("section-title")
        fan_lbl.set_hexpand(True)
        fan_hdr.append(fan_lbl)

        cb_lbl = Gtk.Label(label="CoolBoost™")
        self.sw_coolboost = Gtk.Switch()
        self.sw_coolboost.set_valign(Gtk.Align.CENTER)
        self.sw_coolboost.connect("notify::active", self._on_coolboost)
        fan_hdr.append(cb_lbl)
        fan_hdr.append(self.sw_coolboost)
        fan_card.append(fan_hdr)

        mode_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.fan_mode_btns: dict[str, Gtk.ToggleButton] = {}
        fgrp = None
        for m, title in [("auto", "Auto"), ("max", "Max"), ("custom", "Custom")]:
            b = Gtk.ToggleButton(label=title)
            b.set_hexpand(True)
            if fgrp is None:
                fgrp = b
            else:
                b.set_group(fgrp)
            b.connect("toggled", self._on_fan_mode, m)
            mode_row.append(b)
            self.fan_mode_btns[m] = b
        self.fan_mode_btns["auto"].set_active(True)
        fan_card.append(mode_row)

        sliders_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        sliders_box.set_homogeneous(True)
        self.scale_cpu_fan, self.chk_cpu_auto = self._make_fan_slider(
            sliders_box, "CPU Fan Speed (%)", self._on_custom_fan_apply
        )
        self.scale_gpu_fan, self.chk_gpu_auto = self._make_fan_slider(
            sliders_box, "GPU Fan Speed (%)", self._on_custom_fan_apply
        )
        fan_card.append(sliders_box)
        main_box.append(fan_card)

        # Row 3: Keyboard 4-Zone RGB
        rgb_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        rgb_card.add_css_class("card")
        rgb_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        rgb_title = Gtk.Label(label="Keyboard Lighting (4-Zone RGB)", xalign=0)
        rgb_title.add_css_class("section-title")
        rgb_title.set_hexpand(True)
        rgb_hdr.append(rgb_title)

        btn_rgb_off = Gtk.Button(label="Backlight Off")
        btn_rgb_off.connect("clicked", self._on_rgb_off)
        rgb_hdr.append(btn_rgb_off)
        rgb_card.append(rgb_hdr)

        br_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        br_row.append(Gtk.Label(label="Brightness:"))
        self.scale_brightness = self._make_scale(0, 100, step=25, page=25, initial=100)
        for mark_v in (0, 25, 50, 75, 100):
            self.scale_brightness.add_mark(mark_v, Gtk.PositionType.BOTTOM, None)
        self.scale_brightness.set_hexpand(True)
        br_row.append(self.scale_brightness)
        btn_br = Gtk.Button(label="Set Brightness")
        btn_br.connect("clicked", self._on_brightness)
        br_row.append(btn_br)
        rgb_card.append(br_row)

        self.nb_rgb = Gtk.Notebook()
        rgb_card.append(self.nb_rgb)

        # Static tab
        static_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        static_box.set_margin_top(10)
        zones_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        zones_row.set_homogeneous(True)
        self.zone_pickers: list[Gtk.ColorDialogButton] = []
        self.zone_checks: list[Gtk.CheckButton] = []
        color_dialog = Gtk.ColorDialog()
        for zi in range(1, 5):
            zb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            chk = Gtk.CheckButton(label=f"Zone {zi}")
            chk.set_active(True)
            picker = Gtk.ColorDialogButton(dialog=color_dialog)
            picker.set_rgba(rgb_to_rgba(255, 0, 0))
            zb.append(chk)
            zb.append(picker)
            zones_row.append(zb)
            self.zone_checks.append(chk)
            self.zone_pickers.append(picker)
        static_box.append(zones_row)

        btn_apply_static = Gtk.Button(label="Apply Static 4-Zone Colors")
        btn_apply_static.add_css_class("suggested-action")
        btn_apply_static.connect("clicked", self._on_apply_static)
        static_box.append(btn_apply_static)
        self.nb_rgb.append_page(static_box, Gtk.Label(label="Static"))

        # Dynamic tab
        dyn_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        dyn_box.set_margin_top(10)
        dyn_row1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)

        dyn_row1.append(Gtk.Label(label="Effect:"))
        self.effect_names = ["breathing", "wave", "zoom", "shifting", "neon"]
        self.dd_effect = Gtk.DropDown.new_from_strings(
            ["Breathing", "Wave", "Zoom", "Shifting", "Neon"]
        )
        dyn_row1.append(self.dd_effect)

        dyn_row1.append(Gtk.Label(label="Direction:"))
        self.dir_names = ["left", "right", "up", "down", "rotate_left", "rotate_right"]
        self.dd_dir = Gtk.DropDown.new_from_strings(
            ["Left", "Right", "Up", "Down", "Rotate Left", "Rotate Right"]
        )
        dyn_row1.append(self.dd_dir)

        dyn_row1.append(Gtk.Label(label="Color:"))
        self.dyn_picker = Gtk.ColorDialogButton(dialog=color_dialog)
        self.dyn_picker.set_rgba(rgb_to_rgba(255, 0, 0))
        dyn_row1.append(self.dyn_picker)
        dyn_box.append(dyn_row1)

        dyn_row2 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        dyn_row2.append(Gtk.Label(label="Speed:"))
        self.scale_speed = self._make_scale(1, 9, step=1, page=1, initial=5)
        self.scale_speed.set_hexpand(True)
        dyn_row2.append(self.scale_speed)
        dyn_box.append(dyn_row2)

        btn_apply_dyn = Gtk.Button(label="Apply Dynamic Effect")
        btn_apply_dyn.add_css_class("suggested-action")
        btn_apply_dyn.connect("clicked", self._on_apply_dynamic)
        dyn_box.append(btn_apply_dyn)
        self.nb_rgb.append_page(dyn_box, Gtk.Label(label="Dynamic"))
        main_box.append(rgb_card)

        # Row 4: Advanced Settings
        adv_card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=20)
        adv_card.add_css_class("card")
        adv_lbl = Gtk.Label(label="Advanced Settings", xalign=0)
        adv_lbl.add_css_class("section-title")
        adv_lbl.set_hexpand(True)
        adv_card.append(adv_lbl)

        adv_card.append(Gtk.Label(label="LCD Overdrive"))
        self.sw_overdrive = Gtk.Switch()
        self.sw_overdrive.set_valign(Gtk.Align.CENTER)
        self.sw_overdrive.connect("notify::active", self._on_overdrive)
        adv_card.append(self.sw_overdrive)

        adv_card.append(Gtk.Label(label="Auto-off after 30s idle"))
        self.sw_kb_timeout = Gtk.Switch()
        self.sw_kb_timeout.set_valign(Gtk.Align.CENTER)
        self.sw_kb_timeout.set_tooltip_text(
            "Turns keyboard backlight off after 30s of built-in keyboard inactivity; "
            "typing on the built-in laptop keyboard wakes it back on."
        )
        self.sw_kb_timeout.connect("notify::active", self._on_kb_timeout)
        adv_card.append(self.sw_kb_timeout)
        main_box.append(adv_card)

        self.connect("close-request", self._on_close_request)
        initial_ui_state = ctl.get_rgb_ui_state()
        if bool(initial_ui_state.get("use_fahrenheit", False)):
            self._suppress_signals = True
            try:
                self.use_fahrenheit = True
                self.btn_f.set_active(True)
            finally:
                self._suppress_signals = False
        self._apply_rgb_ui_state(initial_ui_state)
        self._last_state_mtime = self._current_state_mtime()
        self._refresh()
        GLib.timeout_add_seconds(1, self._refresh)
        GLib.timeout_add(250, self._poll_kb_brightness)

    def _make_metric_card(self, parent: Gtk.Box, title: str):
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        card.add_css_class("card")
        lbl_t = Gtk.Label(label=title, xalign=0)
        lbl_t.add_css_class("section-title")
        lbl_temp = Gtk.Label(label="-- °C", xalign=0)
        lbl_temp.add_css_class("metric-value")
        lbl_rpm = Gtk.Label(label="Fan: -- RPM", xalign=0)
        lbl_sub = Gtk.Label(label="", xalign=0)
        lbl_sub.add_css_class("muted")
        card.append(lbl_t)
        card.append(lbl_temp)
        card.append(lbl_rpm)
        card.append(lbl_sub)
        parent.append(card)
        return lbl_temp, lbl_rpm, lbl_sub

    def _make_scale(self, min_val: float, max_val: float, step: float = 1,
                    page: float = 5, initial: float = 50) -> Gtk.Scale:
        adj = Gtk.Adjustment(
            value=initial,
            lower=min_val,
            upper=max_val,
            step_increment=step,
            page_increment=page,
            page_size=0,
        )
        scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=adj)
        scale.set_digits(0)
        scale.set_draw_value(True)
        scale.set_focusable(True)
        scale.set_focus_on_click(True)

        # Strip GTK's built-in unconditional scroll controller and replace with one
        # that scrolls the slider ONLY when the slider itself is focused.
        ctrls = scale.observe_controllers()
        scroll_ctrls = [
            ctrls.get_item(i)
            for i in range(ctrls.get_n_items())
            if isinstance(ctrls.get_item(i), Gtk.EventControllerScroll)
        ]
        for ctrl in scroll_ctrls:
            scale.remove_controller(ctrl)

        click_ctrl = Gtk.GestureClick.new()
        click_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        click_ctrl.connect("pressed", lambda _g, _n, _x, _y, s=scale: s.grab_focus())
        scale.add_controller(click_ctrl)

        scroll_ctrl = Gtk.EventControllerScroll.new(
            Gtk.EventControllerScrollFlags.BOTH_AXES
        )
        scroll_ctrl.set_propagation_phase(Gtk.PropagationPhase.BUBBLE)
        scroll_ctrl.connect("scroll", self._on_scale_scroll)
        scale.add_controller(scroll_ctrl)
        return scale

    def _on_scale_scroll(self, ctrl: Gtk.EventControllerScroll, dx: float, dy: float) -> bool:
        scale = ctrl.get_widget()
        if scale is None or not scale.has_focus():
            return False  # Allow parent ScrolledWindow to keep scrolling
        adj = scale.get_adjustment()
        step = adj.get_page_increment() or adj.get_step_increment() or 1.0
        delta = -dy if abs(dy) >= abs(dx) else dx
        accum = getattr(scale, "_scroll_accum", 0.0) + delta
        if abs(accum) >= 0.5:
            steps = 1 if accum > 0 else -1
            scale._scroll_accum = 0.0
            new_val = max(adj.get_lower(), min(adj.get_upper(), adj.get_value() + steps * step))
            scale.set_value(new_val)
        else:
            scale._scroll_accum = accum
        return True

    def _make_fan_slider(self, parent: Gtk.Box, title: str, cb):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        lbl = Gtk.Label(label=title, xalign=0)
        lbl.set_hexpand(True)
        chk = Gtk.CheckButton(label="Auto")
        chk.connect("toggled", cb)
        top.append(lbl)
        top.append(chk)
        scale = self._make_scale(0, 100, step=1, page=5, initial=50)
        btn = Gtk.Button(label="Apply Speed")
        btn.connect("clicked", cb)
        box.append(top)
        box.append(scale)
        box.append(btn)
        parent.append(box)
        return scale, chk

    def _fmt_temp(self, val_c) -> str:
        if val_c is None:
            return "--"
        c = float(val_c)
        if self.use_fahrenheit:
            return f"{c * 9.0 / 5.0 + 32.0:.0f} °F"
        return f"{c:.0f} °C"

    def _set_msg(self, text: str) -> None:
        self.lbl_feedback.set_label(text)

    def _refresh(self) -> bool:
        st = ctl.get_status()
        loaded = st["driver_loaded"]
        bmof_ok = st["bmof_verified"] == "1"
        self.banner_warn.set_visible(not (loaded and bmof_ok))

        self.lbl_sub.set_label(
            f"Acer Nitro AN515-44 • Driver: {'Loaded' if loaded else 'Not Loaded'}"
            + (f" • BMOF Verified" if bmof_ok else "")
        )

        sensors = st["linux_sensors"]
        cpu_c = st["cpu_temp_wmi_c"] or sensors.get("cpu_temp_k10_c")
        gpu_c = st["gpu_temp_wmi_c"] or sensors.get("dgpu_temp_c") or sensors.get("igpu_temp_amdgpu_c")

        self.lbl_cpu_temp.set_label(self._fmt_temp(cpu_c))
        self.lbl_cpu_rpm.set_label(
            f"Fan: {st['cpu_fan_rpm'] or '--'} RPM"
        )
        self.lbl_cpu_sub.set_label(
            f"k10temp: {self._fmt_temp(sensors.get('cpu_temp_k10_c'))} | Sys: {self._fmt_temp(st['sys_temp_wmi_c'])}"
        )

        self.lbl_gpu_temp.set_label(self._fmt_temp(gpu_c))
        self.lbl_gpu_rpm.set_label(
            f"Fan: {st['gpu_fan_rpm'] or '--'} RPM"
        )
        dgpu_str = sensors.get("dgpu_name", "dGPU idle")
        if "dgpu_util_pct" in sensors:
            dgpu_str = f"{sensors['dgpu_name']} ({sensors['dgpu_util_pct']}%)"
        self.lbl_gpu_sub.set_label(dgpu_str)

        self._suppress_signals = True
        try:
            prof = sensors.get("power_profile")
            if prof in self.pwr_buttons:
                self.pwr_buttons[prof].set_active(True)
            if st["coolboost"] in ("0", "1"):
                self.sw_coolboost.set_active(st["coolboost"] == "1")
            if st["lcd_overdrive"] in ("0", "1"):
                self.sw_overdrive.set_active(st["lcd_overdrive"] == "1")
            if st["kb_backlight_timeout"] in ("0", "1"):
                self.sw_kb_timeout.set_sensitive(True)
                self.sw_kb_timeout.set_tooltip_text(
                    "Turns keyboard backlight off after 30s of built-in keyboard inactivity; "
                    "typing on the built-in laptop keyboard wakes it back on."
                )
                self.sw_kb_timeout.set_active(st["kb_backlight_timeout"] == "1")
            elif loaded:
                self.sw_kb_timeout.set_sensitive(False)
                self.sw_kb_timeout.set_tooltip_text(
                    "30s backlight timeout is not exposed by this BIOS APGe firmware."
                )
            self._sync_kb_brightness_from_hw(st["kb_brightness"])
            cur_mtime = self._current_state_mtime()
            if cur_mtime is not None and cur_mtime != self._last_state_mtime:
                self._last_state_mtime = cur_mtime
                self._apply_rgb_ui_state(ctl.get_rgb_ui_state())
            fm = st["fan_mode"]
            if fm in self.fan_mode_btns and fm != self._last_hw_fan_mode:
                self._last_hw_fan_mode = fm
                self.fan_mode_btns[fm].set_active(True)
        finally:
            self._suppress_signals = False

        return True

    def _current_state_mtime(self) -> float | None:
        try:
            p = ctl.user_state_path()
            return p.stat().st_mtime if p.exists() else None
        except OSError:
            return None

    def _apply_rgb_ui_state(self, st_rgb: dict) -> None:
        prev = self._suppress_signals
        self._suppress_signals = True
        try:
            zones = st_rgb.get("zones", [])
            if isinstance(zones, list) and len(zones) == 4:
                for picker, rgb in zip(self.zone_pickers, zones):
                    if isinstance(rgb, (list, tuple)) and len(rgb) == 3:
                        picker.set_rgba(rgb_to_rgba(int(rgb[0]), int(rgb[1]), int(rgb[2])))

            en = st_rgb.get("zone_enabled", [])
            if isinstance(en, list) and len(en) == 4:
                for chk, flag in zip(self.zone_checks, en):
                    chk.set_active(bool(flag))

            eff = st_rgb.get("effect")
            if eff in self.effect_names:
                self.dd_effect.set_selected(self.effect_names.index(eff))

            direction = st_rgb.get("direction")
            if direction in self.dir_names:
                self.dd_dir.set_selected(self.dir_names.index(direction))

            dcol = st_rgb.get("dyn_color")
            if isinstance(dcol, (list, tuple)) and len(dcol) == 3:
                self.dyn_picker.set_rgba(rgb_to_rgba(int(dcol[0]), int(dcol[1]), int(dcol[2])))

            spd = st_rgb.get("speed")
            if isinstance(spd, (int, float)):
                self.scale_speed.set_value(max(1, min(9, int(spd))))

            self.nb_rgb.set_current_page(1 if st_rgb.get("rgb_mode") == "dynamic" else 0)
        finally:
            self._suppress_signals = prev

    def _sync_kb_brightness_from_hw(self, hw_val_str: str | None) -> None:
        if hw_val_str is None:
            return
        try:
            hw_br = int(hw_val_str)
        except ValueError:
            return
        if hw_br != self._last_hw_kb_brightness:
            self._last_hw_kb_brightness = hw_br
            self.scale_brightness.set_value(ctl.snap_kb_brightness(hw_br))

    def _poll_kb_brightness(self) -> bool:
        self._suppress_signals = True
        try:
            self._sync_kb_brightness_from_hw(ctl.read_sysfs("kb_brightness"))
        finally:
            self._suppress_signals = False
        return True

    def _on_unit_changed(self, btn: Gtk.ToggleButton, use_f: bool):
        if self._suppress_signals or not btn.get_active():
            return
        self.use_fahrenheit = use_f
        ctl.save_state({"use_fahrenheit": use_f})
        self._last_state_mtime = self._current_state_mtime()
        self._refresh()

    def _on_power_toggled(self, btn: Gtk.ToggleButton, prof: str):
        if self._suppress_signals or not btn.get_active():
            return
        try:
            ctl.set_power_profile(prof)
            self._set_msg(f"Power profile set to {prof}.")
        except Exception as e:
            self._set_msg(f"Power profile error: {e}")

    def _on_fan_mode(self, btn: Gtk.ToggleButton, mode: str):
        if self._suppress_signals or not btn.get_active():
            return
        try:
            if mode == "custom":
                ctl.set_fan_mode(
                    "custom",
                    int(self.scale_cpu_fan.get_value()),
                    int(self.scale_gpu_fan.get_value()),
                    self.chk_cpu_auto.get_active(),
                    self.chk_gpu_auto.get_active(),
                )
            else:
                ctl.set_fan_mode(mode)
            self._last_hw_fan_mode = mode
            self._set_msg(f"Fan mode set to {mode}.")
        except Exception as e:
            self._set_msg(f"Fan error: {e}")

    def _on_custom_fan_apply(self, _widget):
        if self._suppress_signals:
            return
        try:
            self._suppress_signals = True
            self.fan_mode_btns["custom"].set_active(True)
            self._suppress_signals = False
            ctl.set_fan_mode(
                "custom",
                int(self.scale_cpu_fan.get_value()),
                int(self.scale_gpu_fan.get_value()),
                self.chk_cpu_auto.get_active(),
                self.chk_gpu_auto.get_active(),
            )
            self._last_hw_fan_mode = "custom"
            self._set_msg("Custom fan settings applied.")
        except Exception as e:
            self._set_msg(f"Custom fan error: {e}")

    def _on_coolboost(self, sw: Gtk.Switch, _pspec):
        if self._suppress_signals:
            return
        try:
            ctl.write_sysfs("coolboost", "1" if sw.get_active() else "0")
            self._set_msg(f"CoolBoost {'enabled' if sw.get_active() else 'disabled'}.")
        except Exception as e:
            self._set_msg(f"CoolBoost error: {e}")

    def _on_overdrive(self, sw: Gtk.Switch, _pspec):
        if self._suppress_signals:
            return
        if not sw.get_active():
            try:
                ctl.write_sysfs("lcd_overdrive", "0")
                self._set_msg("LCD Overdrive disabled.")
            except Exception as e:
                self._set_msg(f"LCD Overdrive error: {e}")
            return

        dlg = Gtk.AlertDialog(
            message="Enable LCD Overdrive?",
            detail=(
                "LCD Overdrive increases pixel response voltage on the laptop's display "
                "to speed up gray-to-gray pixel transitions.\n\n"
                "Effects:\n"
                "• Reduces motion blur and ghosting in fast-moving games and scrolling.\n"
                "• Acer recommendation: keep your screen refresh rate at 144Hz for best results.\n"
                "• Potential side effects: inverse ghosting (bright/dark overshoot halos around "
                "moving edges or text, especially at 60Hz) and slightly higher panel power draw."
            ),
        )
        dlg.set_buttons(["Cancel", "Enable LCD Overdrive"])
        dlg.set_cancel_button(0)
        dlg.set_default_button(1)
        dlg.set_modal(True)
        dlg.choose(self, None, self._on_overdrive_confirm)

    def _on_overdrive_confirm(self, dlg: Gtk.AlertDialog, result):
        try:
            choice = dlg.choose_finish(result)
        except GLib.Error:
            choice = 0
        if choice == 1:
            try:
                ctl.write_sysfs("lcd_overdrive", "1")
                self._set_msg("LCD Overdrive enabled.")
                return
            except Exception as e:
                self._set_msg(f"LCD Overdrive error: {e}")
        self._suppress_signals = True
        try:
            self.sw_overdrive.set_active(False)
        finally:
            self._suppress_signals = False
        if choice == 0:
            self._set_msg("LCD Overdrive left disabled.")

    def _on_kb_timeout(self, sw: Gtk.Switch, _pspec):
        if self._suppress_signals:
            return
        try:
            ctl.write_sysfs("kb_backlight_timeout", "1" if sw.get_active() else "0")
            self._set_msg(f"30s Backlight timeout {'enabled' if sw.get_active() else 'disabled'}.")
        except Exception as e:
            self._set_msg(f"Backlight timeout error: {e}")

    def _on_brightness(self, _btn):
        try:
            val = ctl.snap_kb_brightness(int(round(self.scale_brightness.get_value())))
            self.scale_brightness.set_value(val)
            if self.nb_rgb.get_current_page() == 1:
                eff = self.effect_names[self.dd_effect.get_selected()]
                direction = self.dir_names[self.dd_dir.get_selected()]
                spd = int(self.scale_speed.get_value())
                col = rgba_to_rgb(self.dyn_picker.get_rgba())
                ctl.set_rgb_effect(eff, spd, val, direction, col)
                self._set_msg(f"Dynamic effect '{eff}' brightness set to {val}%.")
            else:
                ctl.write_sysfs("kb_brightness", str(val))
                self._set_msg(f"Keyboard brightness set to {val}%.")
            self._last_hw_kb_brightness = val
        except Exception as e:
            self._set_msg(f"Brightness error: {e}")

    def _on_rgb_off(self, _btn):
        try:
            ctl.write_sysfs("kb_brightness", "0")
            self._last_hw_kb_brightness = 0
            self.scale_brightness.set_value(0)
            self._set_msg("Keyboard backlight turned off (use Fn+F10 or Set Brightness to turn back on).")
        except Exception as e:
            self._set_msg(f"RGB off error: {e}")

    def _on_apply_static(self, _btn):
        try:
            zones = [rgba_to_rgb(p.get_rgba()) for p in self.zone_pickers]
            en = tuple(1 if c.get_active() else 0 for c in self.zone_checks)
            br = ctl.snap_kb_brightness(int(round(self.scale_brightness.get_value())))
            self.scale_brightness.set_value(br)
            ctl.set_rgb_static(zones, en, br)  # type: ignore[arg-type]
            self._last_hw_kb_brightness = br
            self._last_state_mtime = self._current_state_mtime()
            self._set_msg("Static 4-zone RGB applied.")
        except Exception as e:
            self._set_msg(f"Static RGB error: {e}")

    def _on_apply_dynamic(self, _btn):
        try:
            eff = self.effect_names[self.dd_effect.get_selected()]
            direction = self.dir_names[self.dd_dir.get_selected()]
            spd = int(self.scale_speed.get_value())
            br = ctl.snap_kb_brightness(int(round(self.scale_brightness.get_value())))
            self.scale_brightness.set_value(br)
            col = rgba_to_rgb(self.dyn_picker.get_rgba())
            ctl.set_rgb_effect(eff, spd, br, direction, col)
            self._last_hw_kb_brightness = br
            self._last_state_mtime = self._current_state_mtime()
            self._set_msg(f"Dynamic effect '{eff}' applied.")
        except Exception as e:
            self._set_msg(f"Dynamic RGB error: {e}")

    def _on_reset_defaults(self, _btn):
        ctl.restore_safe_defaults()
        self._suppress_signals = True
        try:
            self.fan_mode_btns["auto"].set_active(True)
            self.scale_brightness.set_value(100)
        finally:
            self._suppress_signals = False
        self._apply_rgb_ui_state(ctl.get_rgb_ui_state())
        self._last_state_mtime = self._current_state_mtime()
        self._refresh()
        self._set_msg("Restored default Auto fans and Static Red 100% keyboard backlight.")

    def _on_close_request(self, _win):
        if self.chk_reset_exit.get_active():
            ctl.restore_safe_defaults()
        return False


class NitroSenseApp(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="org.local.NitroSenseLinux")

    def do_activate(self):
        win = self.props.active_window
        if not win:
            win = NitroSenseWindow(self)
        win.present()


if __name__ == "__main__":
    app = NitroSenseApp()
    app.run(None)
