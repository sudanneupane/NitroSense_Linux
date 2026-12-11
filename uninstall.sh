#!/usr/bin/env bash
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Please run as root: sudo nitrosense-uninstall (or sudo ./uninstall.sh)"
    exit 1
fi

KVER="$(uname -r)"
rmmod nitrosense_wmi 2>/dev/null || true
rm -f "/lib/modules/$KVER/extra/nitrosense_wmi.ko"
rm -f /etc/modules-load.d/nitrosense_wmi.conf
rm -f /etc/udev/rules.d/99-nitrosense.rules
rm -f /etc/udev/hwdb.d/99-nitrosense-keyboard.hwdb

rm -f /usr/local/bin/nitrosense-ctl
rm -f /usr/local/bin/nitrosense-gui
rm -f /usr/local/bin/nitrosense-uninstall
rm -rf /usr/local/share/nitrosense-linux
rm -f /usr/local/share/applications/nitrosense-linux.desktop
rm -f /usr/local/share/icons/hicolor/256x256/apps/nitrosense-linux.png

if [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != "root" ]]; then
    USER_HOME="$(getent passwd "$SUDO_USER" | cut -d: -f6)"
    rm -f "$USER_HOME/.local/share/applications/nitrosense-linux.desktop"
fi

depmod -a "$KVER"
systemd-hwdb update
udevadm control --reload-rules
udevadm trigger --subsystem-match=input

if command -v gtk-update-icon-cache >/dev/null 2>&1 && [[ -d /usr/local/share/icons/hicolor ]]; then
    gtk-update-icon-cache -q -f -t /usr/local/share/icons/hicolor || true
fi
if command -v update-desktop-database >/dev/null 2>&1 && [[ -d /usr/local/share/applications ]]; then
    update-desktop-database -q /usr/local/share/applications || true
fi

echo "NitroSense Linux uninstalled cleanly."
