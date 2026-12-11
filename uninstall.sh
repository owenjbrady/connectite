#!/bin/sh
# Removes Connectite and leaves a live share running.
# --user removes the copy in the home directory. With no arguments, remove
# the system install and stop IPv6 DHCP. The LAN share stays up until you
# stop it in the app or in NetworkManager.
# By Owen Brady
set -eu

MODE=system
case "${1:-}" in
    "") MODE=system ;;
    --user) MODE=user ;;
    -h|--help)
        echo "Usage: ./uninstall.sh [--user]"
        exit 0
        ;;
    *)
        echo "Usage: ./uninstall.sh [--user]" >&2
        exit 1
        ;;
esac

if [ "$MODE" = "system" ] && [ "$(id -u)" -ne 0 ]; then
    exec sudo -- "$0"
fi

if [ "$MODE" = "user" ]; then
    PREFIX=${HOME}/.local
    TARGET_HOME=${HOME}
else
    PREFIX=/usr
    TARGET_HOME=${HOME}
    if [ -n "${SUDO_USER:-}" ]; then
        TARGET_HOME=$(getent passwd "$SUDO_USER" | cut -d: -f6)
    fi
fi

if [ "$MODE" = "system" ]; then
    if [ -x /usr/local/libexec/connectite-ipv6-dhcp ]; then
        /usr/local/libexec/connectite-ipv6-dhcp --stop || true
    fi
    if [ -x /usr/libexec/connectite-ipv6-dhcp ]; then
        /usr/libexec/connectite-ipv6-dhcp --stop || true
    fi
    rm -f /usr/local/libexec/connectite-ipv6-dhcp
    rm -f /usr/libexec/connectite-ipv6-dhcp
    rm -f /usr/share/polkit-1/actions/com.owenbrady.connectite.policy
    rm -rf /var/lib/connectite /run/connectite
fi

rm -f "$PREFIX/bin/connectite"
rm -f "$PREFIX/share/applications/connectite.desktop"
rm -f "$PREFIX/share/icons/hicolor/scalable/apps/connectite.svg"
rm -rf "$PREFIX/share/connectite"
rm -rf "$PREFIX/share/doc/connectite"

if [ -n "$TARGET_HOME" ]; then
    rm -f "$TARGET_HOME/Desktop/Connectite for Linux.desktop"
    rm -f "$TARGET_HOME/Desktop/Connectite.desktop"
    rm -f "$TARGET_HOME/.config/autostart/connectite.desktop"
fi

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$PREFIX/share/applications" >/dev/null 2>&1 || true
fi

echo "Connectite for Linux has been removed."
echo "A share that is already running stays up until you stop it in the app, or with NetworkManager."
if [ "$MODE" = "system" ]; then
    echo "IPv6 DHCP has been stopped. IPv4 sharing stays up."
fi
