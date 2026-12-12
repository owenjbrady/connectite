#!/bin/sh
# Builds the Connectite .deb for LMDE, Debian, and Ubuntu.
# The package installs the window, the root helper, and the menu entry.
# By Owen Brady
set -eu

ROOT=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
VERSION=$(sed -n 's/^APP_VERSION = "\([^"]*\)"/\1/p' "$ROOT/connectite.py" | head -n 1)
if [ -z "$VERSION" ]; then
    echo "Could not read APP_VERSION from connectite.py" >&2
    exit 1
fi
PKG=connectite
STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT

mkdir -p \
    "$STAGE/DEBIAN" \
    "$STAGE/usr/bin" \
    "$STAGE/usr/libexec" \
    "$STAGE/usr/share/connectite" \
    "$STAGE/usr/share/polkit-1/actions" \
    "$STAGE/usr/share/applications" \
    "$STAGE/usr/share/icons/hicolor/scalable/apps"

install -m 0644 "$ROOT/backend.py" "$STAGE/usr/share/connectite/backend.py"
install -m 0755 "$ROOT/connectite.py" "$STAGE/usr/share/connectite/connectite.py"
install -m 0644 "$ROOT/ipv6dhcp.py" "$STAGE/usr/share/connectite/ipv6dhcp.py"
install -m 0644 "$ROOT/qr.py" "$STAGE/usr/share/connectite/qr.py"
install -m 0755 "$ROOT/ipv6dhcp.py" "$STAGE/usr/libexec/connectite-ipv6-dhcp"
install -m 0644 "$ROOT/com.owenbrady.connectite.policy" \
    "$STAGE/usr/share/polkit-1/actions/com.owenbrady.connectite.policy"
install -m 0644 "$ROOT/connectite.svg" "$STAGE/usr/share/connectite/connectite.svg"
install -m 0644 "$ROOT/help.txt" "$STAGE/usr/share/connectite/help.txt"
install -m 0644 "$ROOT/connectite.svg" "$STAGE/usr/share/icons/hicolor/scalable/apps/connectite.svg"
install -d "$STAGE/usr/share/doc/connectite"
install -m 0644 "$ROOT/README.md" "$STAGE/usr/share/doc/connectite/README.md"

cat > "$STAGE/usr/bin/connectite" << 'EOF'
#!/bin/sh
exec /usr/bin/python3 /usr/share/connectite/connectite.py "$@"
EOF
chmod 0755 "$STAGE/usr/bin/connectite"

cat > "$STAGE/usr/share/applications/connectite.desktop" << 'EOF'
[Desktop Entry]
Version=1.0
Type=Application
Name=Connectite
GenericName=Easy software router
Comment=Easy software router for Debian and Ubuntu
Exec=/usr/bin/connectite
Icon=/usr/share/connectite/connectite.svg
Terminal=false
Categories=Network;
Keywords=hotspot;ethernet;dhcp;share;router;wifi;
StartupNotify=true
EOF
chmod 0644 "$STAGE/usr/share/applications/connectite.desktop"

cat > "$STAGE/DEBIAN/control" << EOF
Package: $PKG
Version: $VERSION
Section: net
Priority: optional
Architecture: all
Depends: python3, python3-gi, gir1.2-gtk-3.0, gir1.2-gdkpixbuf-2.0, network-manager, dnsmasq-base, wpasupplicant, wireless-regdb, iw, iproute2, polkitd | policykit-1
Maintainer: Owen Brady <11199341+owenjbrady@users.noreply.github.com>
Description: Easy software router
 Connectite for Linux is an easy software router for LMDE, Debian, and Ubuntu.
 The WAN is the connection this computer already has. That can be Wi-Fi,
 Ethernet, a USB Android phone, or no internet. The LAN is any Ethernet adapter, or a Wi-Fi broadcast.
 A Wi-Fi broadcast can use WPA2, WPA3, Enhanced Open, or Open, on 2.4 GHz or 5 GHz.
 The LAN gets addresses, names, and a status page. IPv6 DHCP can
 hand a spare prefix to another router.
EOF
chmod 0644 "$STAGE/DEBIAN/control"

cat > "$STAGE/DEBIAN/prerm" << 'EOF'
#!/bin/sh
set -e
if [ "$1" = "remove" ] && [ -x /usr/libexec/connectite-ipv6-dhcp ]; then
    /usr/libexec/connectite-ipv6-dhcp --stop || true
    /usr/libexec/connectite-ipv6-dhcp --router-stop || true
fi
exit 0
EOF
chmod 0755 "$STAGE/DEBIAN/prerm"

cat > "$STAGE/DEBIAN/postinst" << 'EOF'
#!/bin/sh
set -e
# Clear any stale user-local install for the invoking user so it cannot shadow /usr/bin/connectite.
TARGET_USER=""
if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ]; then
    TARGET_USER="$SUDO_USER"
elif [ -n "${PKEXEC_UID:-}" ] && [ "$PKEXEC_UID" != "0" ]; then
    TARGET_USER=$(getent passwd "$PKEXEC_UID" 2>/dev/null | cut -d: -f1 || true)
fi
if [ -n "$TARGET_USER" ]; then
    TARGET_HOME=$(getent passwd "$TARGET_USER" 2>/dev/null | cut -d: -f6 || true)
    if [ -n "$TARGET_HOME" ] && [ "$TARGET_HOME" != "/" ] && [ -d "$TARGET_HOME" ]; then
        rm -f \
            "$TARGET_HOME/.local/bin/connectite" \
            "$TARGET_HOME/.local/share/applications/connectite.desktop" \
            "$TARGET_HOME/.local/share/icons/hicolor/scalable/apps/connectite.svg" || true
        rm -rf \
            "$TARGET_HOME/.local/share/connectite" \
            "$TARGET_HOME/.local/share/doc/connectite" || true
        if command -v update-desktop-database >/dev/null 2>&1 && [ -d "$TARGET_HOME/.local/share/applications" ]; then
            update-desktop-database -q "$TARGET_HOME/.local/share/applications" || true
        fi
        SHORTCUT="$TARGET_HOME/Desktop/Connectite.desktop"
        if [ -f "$SHORTCUT" ] && grep -q '\.local/bin/connectite' "$SHORTCUT" 2>/dev/null; then
            cp /usr/share/applications/connectite.desktop "$SHORTCUT" || true
            chmod 0755 "$SHORTCUT" || true
            chown "${TARGET_USER}:${TARGET_USER}" "$SHORTCUT" 2>/dev/null || true
        fi
    fi
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database -q /usr/share/applications || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f /usr/share/icons/hicolor >/dev/null 2>&1 || true
fi
exit 0
EOF
chmod 0755 "$STAGE/DEBIAN/postinst"

cat > "$STAGE/DEBIAN/postrm" << 'EOF'
#!/bin/sh
set -e
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database -q /usr/share/applications || true
fi
exit 0
EOF
chmod 0755 "$STAGE/DEBIAN/postrm"

OUT="$ROOT/${PKG}_${VERSION}_all.deb"
find "$STAGE" -type d -exec chmod 755 {} +
dpkg-deb --root-owner-group --build "$STAGE" "$OUT"
echo "Built $OUT"
echo "Install it with: sudo apt install ./$(basename "$OUT")"

