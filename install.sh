#!/usr/bin/env bash
set -euo pipefail

MODE="install"
usage() {
    cat <<'EOF'
Usage: sudo ./install.sh [--inspect | --test | --install | --help]

Modes:
  (default) / --install  Build with live BIOS BMOF IDs, install kernel module,
                          enable boot auto-load (/etc/modules-load.d), udev/hwdb
                          rules, CLI/GUI in /usr/local/bin & /usr/local/share,
                          and desktop launcher (with assets/nitrosense.png if
                          present).
  --test                 Safe manual test mode: extract BIOS BMOF IDs, build
                          nitrosense_wmi.ko, and load it ephemerally via insmod
                          with temporary in-memory sysfs permissions. Makes NO
                          changes to /lib/modules, /etc, /usr/local, or desktop
                          entries; a reboot or 'sudo rmmod nitrosense_wmi' reverts.
  --inspect              Extract BIOS BMOF IDs and compile nitrosense_wmi.ko
                          without loading any kernel module or touching system dirs.
  -h, --help             Show this help message.
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --inspect) MODE="inspect" ;;
        --test)    MODE="test" ;;
        --install) MODE="install" ;;
        -h|--help) usage; exit 0 ;;
        *)
            echo "Unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
    shift
done

if [[ $EUID -ne 0 ]]; then
    echo "Please run as root: sudo ./install.sh ${MODE:+--$MODE}"
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BMOF_PATH="/sys/bus/wmi/devices/05901221-D566-11D1-B2F0-00A0C9062910/bmof"
WMI_SYSFS_DIR="/sys/bus/wmi/devices/7A4DDFE7-5B5D-40B4-8595-4408E0CC7F56"
KVER="$(uname -r)"

APP_DIR="/usr/local/share/nitrosense-linux"
BIN_DIR="/usr/local/bin"
DESKTOP_DIR="/usr/local/share/applications"
ICON_DIR="/usr/local/share/icons/hicolor/256x256/apps"
ICON_SRC="$SCRIPT_DIR/assets/nitrosense.png"

run_unpriv() {
    if [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != "root" ]]; then
        sudo -u "$SUDO_USER" "$@"
    else
        "$@"
    fi
}

echo "[1/6] Checking local BIOS BMOF (mode: $MODE)..."
if [[ ! -r "$BMOF_PATH" ]]; then
    echo "ERROR: $BMOF_PATH not found. Is wmi_bmof loaded?"
    exit 1
fi

BMF2MOF_BIN=""
if command -v bmf2mof >/dev/null 2>&1; then
    BMF2MOF_BIN="$(command -v bmf2mof)"
elif [[ -x "$SCRIPT_DIR/.build_bmfdec/bmf2mof" ]]; then
    BMF2MOF_BIN="$SCRIPT_DIR/.build_bmfdec/bmf2mof"
else
    echo "[1b] Building bmf2mof (from pali/bmfdec) inside $SCRIPT_DIR/.build_bmfdec..."
    BUILD_DIR="$SCRIPT_DIR/.build_bmfdec"
    rm -rf "$BUILD_DIR"
    run_unpriv git clone --depth 1 https://github.com/pali/bmfdec.git "$BUILD_DIR"
    run_unpriv make -C "$BUILD_DIR"
    BMF2MOF_BIN="$BUILD_DIR/bmf2mof"
fi

echo "[2/6] Extracting AcerGamingFunction & APGeAction method IDs from BIOS BMOF..."
cat "$BMOF_PATH" | run_unpriv bash -c '"$1" > "$2"' _ "$BMF2MOF_BIN" "$SCRIPT_DIR/kernel/bios.mof"
run_unpriv python3 "$SCRIPT_DIR/kernel/gen_wmi_ids.py" "$SCRIPT_DIR/kernel/bios.mof" "$SCRIPT_DIR/kernel/wmi_ids.h"

echo "[3/6] Building nitrosense_wmi.ko for kernel $KVER..."
run_unpriv make -C "$SCRIPT_DIR/kernel" clean
run_unpriv make -C "$SCRIPT_DIR/kernel"
run_unpriv chmod +x "$SCRIPT_DIR/nitrosense_ctl.py" "$SCRIPT_DIR/nitrosense_gui.py" "$SCRIPT_DIR/uninstall.sh"

if [[ "$MODE" == "inspect" ]]; then
    echo
    echo "Inspect build complete (--inspect). No kernel module was loaded and no system files were modified."
    echo "Review generated files:"
    echo "  $SCRIPT_DIR/kernel/bios.mof"
    echo "  $SCRIPT_DIR/kernel/wmi_ids.h"
    echo "Next, test ephemerally with: sudo ./install.sh --test"
    exit 0
fi

if [[ "$MODE" == "test" ]]; then
    echo "[4/6] Loading nitrosense_wmi.ko ephemerally via insmod (no persistent changes)..."
    rmmod nitrosense_wmi 2>/dev/null || true
    insmod "$SCRIPT_DIR/kernel/nitrosense_wmi.ko"

    for _ in $(seq 1 20); do
        [[ -e "$WMI_SYSFS_DIR/fan_mode" ]] && break
        sleep 0.1
    done

    for attr in fan_mode fan_speed_cpu fan_speed_gpu coolboost lcd_overdrive \
                kb_backlight_timeout kb_zone_color kb_all_zones kb_zone_enable \
                kb_effect kb_brightness; do
        if [[ -e "$WMI_SYSFS_DIR/$attr" ]]; then
            chmod a+w "$WMI_SYSFS_DIR/$attr"
        fi
    done

    echo "[5/6] Skipping persistent file installation in --test mode."
    echo "[6/6] Recent kernel log messages:"
    dmesg | grep -iE 'nitrosense|wmi' | tail -n 10 || true
    echo
    echo "Safe test mode active! Nothing was written to /etc, /lib/modules, /usr/local, or desktop entries."
    echo "Test with:"
    echo "  python3 $SCRIPT_DIR/nitrosense_ctl.py status"
    echo "  python3 $SCRIPT_DIR/nitrosense_gui.py"
    echo "To unload immediately: sudo rmmod nitrosense_wmi (or simply reboot)."
    echo "To install permanently once verified: sudo ./install.sh"
    exit 0
fi

echo "[4/6] Installing kernel module, boot auto-load, and udev/hwdb rules..."
mkdir -p "/lib/modules/$KVER/extra"
install -m 644 "$SCRIPT_DIR/kernel/nitrosense_wmi.ko" "/lib/modules/$KVER/extra/nitrosense_wmi.ko"
depmod -a "$KVER"

install -m 644 "$SCRIPT_DIR/udev/99-nitrosense.rules" /etc/udev/rules.d/99-nitrosense.rules
install -m 644 "$SCRIPT_DIR/udev/99-nitrosense-keyboard.hwdb" /etc/udev/hwdb.d/99-nitrosense-keyboard.hwdb
echo "nitrosense_wmi" > /etc/modules-load.d/nitrosense_wmi.conf

rmmod nitrosense_wmi 2>/dev/null || true
modprobe nitrosense_wmi
systemd-hwdb update
udevadm control --reload-rules
udevadm trigger --subsystem-match=wmi
udevadm trigger --subsystem-match=input

echo "[5/6] Installing CLI, GUI, and uninstaller to $BIN_DIR and $APP_DIR..."
mkdir -p "$APP_DIR" "$BIN_DIR"
install -m 755 "$SCRIPT_DIR/nitrosense_ctl.py" "$APP_DIR/nitrosense_ctl.py"
install -m 755 "$SCRIPT_DIR/nitrosense_gui.py" "$APP_DIR/nitrosense_gui.py"
install -m 755 "$SCRIPT_DIR/uninstall.sh" "$APP_DIR/uninstall.sh"

ln -sfn "$APP_DIR/nitrosense_ctl.py" "$BIN_DIR/nitrosense-ctl"
ln -sfn "$APP_DIR/nitrosense_gui.py" "$BIN_DIR/nitrosense-gui"
ln -sfn "$APP_DIR/uninstall.sh" "$BIN_DIR/nitrosense-uninstall"

echo "[6/6] Installing desktop launcher and icon..."
ICON_LINE=""
ICON_DST="$ICON_DIR/nitrosense-linux.png"
if [[ -f "$ICON_SRC" ]]; then
    mkdir -p "$ICON_DIR"
    if [[ ! -f /usr/local/share/icons/hicolor/index.theme && -f /usr/share/icons/hicolor/index.theme ]]; then
        install -m 644 /usr/share/icons/hicolor/index.theme /usr/local/share/icons/hicolor/index.theme
    fi
    if python3 - "$ICON_SRC" "$ICON_DST" <<'PYEOF' 2>/dev/null; then
import sys
import gi
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf

src, dst = sys.argv[1], sys.argv[2]
pb = GdkPixbuf.Pixbuf.new_from_file(src)
if pb.get_width() > 256 or pb.get_height() > 256:
    pb = pb.scale_simple(256, 256, GdkPixbuf.InterpType.HYPER)
pb.savev(dst, "png", [], [])
PYEOF
        chmod 644 "$ICON_DST"
    else
        install -m 644 "$ICON_SRC" "$ICON_DST"
    fi
    ICON_LINE="Icon=$ICON_DST"
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
        gtk-update-icon-cache -q -f -t /usr/local/share/icons/hicolor || true
    fi
else
    echo "Note: $ICON_SRC not found; creating launcher without custom PNG icon."
fi

mkdir -p "$DESKTOP_DIR"
cat > "$DESKTOP_DIR/nitrosense-linux.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=NitroSense Linux
Comment=Fan, RGB Keyboard, and Hardware Control for Acer Nitro AN515-44
Exec=$BIN_DIR/nitrosense-gui
${ICON_LINE}
Terminal=false
Categories=System;Settings;HardwareSettings;
StartupWMClass=org.local.NitroSenseLinux
EOF
chmod 644 "$DESKTOP_DIR/nitrosense-linux.desktop"

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database -q "$DESKTOP_DIR" || true
fi

# Clean up any legacy per-user desktop entry from earlier in-place installs
if [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != "root" ]]; then
    USER_HOME="$(getent passwd "$SUDO_USER" | cut -d: -f6)"
    rm -f "$USER_HOME/.local/share/applications/nitrosense-linux.desktop"
fi

echo
echo "Done! Installed system-wide. You may safely move or delete this source directory."
echo "Run from anywhere:"
echo "  nitrosense-ctl status"
echo "  nitrosense-gui"
echo "To uninstall later from anywhere:"
echo "  sudo nitrosense-uninstall"
