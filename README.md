# NitroSense Linux

![License: GPL-2.0-only](https://img.shields.io/badge/License-GPL--2.0--only-blue.svg)
![Platform: Linux](https://img.shields.io/badge/Platform-Linux-lightgrey.svg)
![Target: Acer Nitro](https://img.shields.io/badge/Target-Acer%20Nitro%20v3.1-red.svg)

A native Linux kernel WMI + `hwmon` driver, CLI tool, and GTK 4 desktop application bringing Acer NitroSense hardware controls (fan speeds, CoolBoost, 4-zone RGB lighting, LCD Overdrive, and 30s backlight auto-off) to Linux.

## Screenshot

![NitroSense Linux Interface](assets/screenshot.png)

## Features

* **Live Telemetry (`°C` / `°F`):** CPU, GPU, and System temperatures plus CPU & GPU fan RPM via ACPI WMI (`nitrosense` hwmon) and Linux sensors (`k10temp`, `amdgpu`, `nvidia-smi`).
* **Fan Control:** `Auto`, `Max`, and `Custom` per-fan speed sliders (`0–100%`) with independent CPU/GPU auto toggles and **CoolBoost™**.
* **Power Plans:** Integrates with `system76-power` (Pop!_OS), `powerprofilesctl`, or `/sys/firmware/acpi/platform_profile` (`Power Saver`, `Balanced`, `High-Performance`).
* **4-Zone RGB Keyboard & Effects:**
  * Per-zone colors & enable toggles in **Static** mode
  * Dynamic effects (**Breathing**, **Wave**, **Zoom**, **Shifting**, **Neon**) with speed and direction controls
  * Brightness control (`0%`, `25%`, `50%`, `75%`, `100%`) with live `Fn+F9` / `Fn+F10` sync to BIOS/WMI and 30s-timeout resume consistency
  * Persistent lighting & unit preferences saved across restarts in `~/.config/nitrosense-linux/state.json`
* **Hardware Toggles:**
  * **LCD Overdrive** (with confirmation dialog detailing effects and trade-offs)
  * **Auto-off after 30s idle** keyboard backlight timeout (dynamically probes `APGeAction` hotkey slots `0..255`)

## How It Was Made

1. **Reverse Engineering:** The official Windows Acer NitroSense `3.01.3016` binaries (`NitroSense.exe`, `PSSvc.exe`, `PSAdminAgent.exe`) and model configuration profiles (`Plugs/*/HW_Support.ini` and `Feature.ini`) were analyzed using **REA (Reverse Engineer Anything)** inside **Antigravity** to recover the `AcerGamingFunction` and `APGeAction` WMI method IDs, binary payload layouts, RGB/fan control sequences, and hotkey scancode handling (`E0 6F` / `E0 70`).
2. **Native Linux Kernel Driver (`kernel/nitrosense_wmi.c`):** Built an out-of-tree Linux WMI + `hwmon` driver that binds cleanly to Acer's ACPI WMI GUIDs, exposes sysfs controls, passively observes `i8042` backlight hotkeys to keep BIOS wake brightness synchronized, and compiles dynamically against the target machine's own decompiled ACPI BMOF (`bmf2mof` + `gen_wmi_ids.py`).
3. **Desktop App & CLI (`nitrosense_gui.py`, `nitrosense_ctl.py`):** Built a Python/GTK 4 interface and CLI frontend with unprivileged udev sysfs permissions and a system-wide installer.

## Device Compatibility

> Compatibility tiers below are derived from the `Feature.ini` and `HW_Support.ini` hardware profiles shipped in NitroSense `3.01.3016`. Because `install.sh` extracts `WmiMethodId` values from your laptop's own ACPI BMOF (`wmi_bmof`) at build time, compatible models automatically use their BIOS's exact method IDs.

| Status | Model(s) | Notes |
| :--- | :--- | :--- |
| **Tested & Working** | **Acer Nitro AN515-44** (`Stonic_RNS`) | Verified on live hardware (Linux `7.2.15`, Pop!_OS). Dual fans, 4-zone RGB, `Fn+F9`/`Fn+F10` sync, 30s timeout, CoolBoost, and LCD Overdrive confirmed. |
| **Mostly Compatible** *(same v3.1 dual-fan + 4-zone RGB profile)* | `Nitro AN515-43`, `Nitro AN515-54`, `Nitro AN515-55`, `Nitro AN517-51`, `Nitro AN517-52`, `Nitro AN715-41`, `Nitro AN715-51`, `Nitro AN715-52`, `N9500-A` | Ship identical `Feature.ini` (`Type=1`) and `HW_Support.ini` (`LightingType Type:1`, `CPU=1`, `GPU=1`) in NitroSense `3.01.3016`. Intel models rely on WMI for CPU temp (`k10temp` is AMD-only), and `udev/99-nitrosense-keyboard.hwdb` currently scopes `atkbd` scancode silencing to `AN515-44`. |
| **Potentially Working** *(older v3.1 single-profile layout)* | `Nitro AN515-42`, `Nitro AN515-52`, `Nitro AN515-53` | Ship `Feature.ini` `Type=0` without `HW_Support.ini`. Fan control, temps, and CoolBoost may work if their BIOS exposes `AcerGamingFunction` / `APGeAction`, while 4-zone RGB or LCD Overdrive may be unsupported on single-color models. |
| **Other** | All other Acer Nitro / Predator laptops | **Untested.** Newer NitroSense v4 / PredatorSense v4 WMI protocols, single-fan models, or per-key RGB models may require code changes. |

## Requirements

* Linux kernel headers for your running kernel (`linux-headers-$(uname -r)`)
* `build-essential`, `git`, `python3`, PyGObject / GTK 4 (`python3-gi`, `gir1.2-gtk-4.0`)
* `wmi_bmof` kernel module loaded (standard on Acer laptops)
* *(Note: If Secure Boot is enabled, unsigned out-of-tree `.ko` modules require enrolling a MOK key or disabling Secure Boot.)*

## Installation

1. **Clone the repository:**
   ```bash
   git clone https://github.com/sudanneupane/NitroSense_Linux.git
   cd NitroSense_Linux
   chmod +x install.sh uninstall.sh
   ```
2. **Optional — Add a custom launcher icon:**
   Save a transparent PNG logo (recommended `256x256` or `512x512` RGBA) to [`assets/nitrosense.png`](assets/nitrosense.png).
3. **Inspect / Test / Install:**
   ```bash
   # 1. Recommended first step: extract local BIOS WMI IDs & compile without loading
   sudo ./install.sh --inspect

   # 2. Safe ephemeral test (loads via insmod only; cleared on reboot or rmmod)
   sudo ./install.sh --test

   # 3. Full system-wide installation
   sudo ./install.sh
   ```

### Installed Locations (`sudo ./install.sh`)
* **Executables on `$PATH`:** `/usr/local/bin/nitrosense-gui`, `/usr/local/bin/nitrosense-ctl`, `/usr/local/bin/nitrosense-uninstall`
* **Application files:** `/usr/local/share/nitrosense-linux/`
* **Launcher & icon:** `/usr/local/share/applications/nitrosense-linux.desktop`, `/usr/local/share/icons/hicolor/256x256/apps/nitrosense-linux.png`
* **Kernel module & boot auto-load:** `/lib/modules/$(uname -r)/extra/nitrosense_wmi.ko`, `/etc/modules-load.d/nitrosense_wmi.conf`
* **Udev & hwdb rules:** `/etc/udev/rules.d/99-nitrosense.rules`, `/etc/udev/hwdb.d/99-nitrosense-keyboard.hwdb`

Once installed system-wide, you can safely move or delete the cloned repository directory.

## Usage

Launch the desktop UI from your application menu (**NitroSense Linux**) or run:
```bash
nitrosense-gui
```

Or use the CLI:
```bash
nitrosense-ctl status
nitrosense-ctl fan auto
nitrosense-ctl fan max
nitrosense-ctl fan custom --cpu 70 --gpu 80
nitrosense-ctl coolboost on
nitrosense-ctl overdrive on
nitrosense-ctl kb-timeout on
nitrosense-ctl rgb static '#FF0000' '#00FF00' '#0000FF' '#FFFFFF' --brightness 100
nitrosense-ctl rgb effect wave --speed 5 --brightness 100 --direction right --color '#FF0000'
nitrosense-ctl power performance
```

## Uninstall

From anywhere (even if you deleted the repository folder):
```bash
sudo nitrosense-uninstall
```
Or from inside the repository:
```bash
sudo ./uninstall.sh
```

## Credits

* **Project Creator, Development, Reverse Engineering and Hardware Testing:** Sudan Neupane / [@sudanneupane](https://github.com/sudanneupane), built with **Antigravity** and **REA (Reverse Engineer Anything)** [morluto/rea](https://github.com/morluto/rea)
* **BMOF Decompilation Tooling:** [`pali/bmfdec`](https://github.com/pali/bmfdec) (cloned and built locally during `install.sh` if `bmf2mof` is not installed)

## License

This project is licensed under the **GNU General Public License v2.0 only (`GPL-2.0-only`)** — see the [LICENSE](LICENSE) file for the full text.

Anyone is free to use, fork, modify, and redistribute this software, provided all distributed modifications and derivative works remain free and open-source under the same GPL-2.0 license.
