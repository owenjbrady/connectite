#!/bin/sh
# Installs Connectite on Debian, Ubuntu, and LMDE.
# With no arguments, install it for everyone. --user copies it into the home
# directory and does not install packages. --check only reports what is there.
# By Owen Brady
set -eu

ROOT=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
APP_ID=connectite
# Desktop Entry Version is the file spec, not the app version. This name
# stays clear of VERSION, which /etc/os-release overwrites when it is read.
DESKTOP_VERSION=1.0

# Runtime packages. polkit is polkitd on current Debian, Ubuntu, and LMDE,
# and policykit-1 on older Ubuntu releases. One of those two is required.
PACKAGES="python3 python3-gi gir1.2-gtk-3.0 gir1.2-gdkpixbuf-2.0 network-manager dnsmasq-base wpasupplicant wireless-regdb iw iproute2"

usage() {
    echo "Usage: ./install.sh [--user | --check]"
    echo "Install Connectite for Linux, an easy software router for Debian and Ubuntu."
    echo "Works on LMDE, Debian, Ubuntu, and other Debian or Ubuntu derivatives."
    echo "  (no arguments)  install for everyone. Asks for an administrator password."
    echo "                  Installs: $PACKAGES"
    echo "                  and polkitd or policykit-1."
    echo "  --user          install for the current user only. Does not install packages."
    echo "  --check         report the system and whether the packages are installed."
}

os_supported() {
    blob=$(printf '%s %s %s' "$1" "$2" "$3" | tr '[:upper:]' '[:lower:]')
    case "$blob" in
        *debian*|*ubuntu*|*linuxmint*|*lmde*) return 0 ;;
        *) return 1 ;;
    esac
}

load_os() {
    ID=""
    ID_LIKE=""
    NAME=""
    PRETTY_NAME="unknown"
    if [ -r /etc/os-release ]; then
        # shellcheck disable=SC1091
        . /etc/os-release
    fi
}

package_installed() {
    dpkg-query -W -f='${Status}' "$1" 2>/dev/null | grep -q 'install ok installed'
}

polkit_installed() {
    package_installed polkitd || package_installed policykit-1
}

tool_ok() {
    if command -v "$1" >/dev/null 2>&1; then
        return 0
    fi
    for dir in /usr/sbin /sbin /usr/bin /bin; do
        if [ -x "$dir/$1" ]; then
            return 0
        fi
    done
    return 1
}

python_ok() {
    python3 -c "import gi; gi.require_version('Gtk', '3.0'); gi.require_version('GdkPixbuf', '2.0'); from gi.repository import Gtk, GdkPixbuf" >/dev/null 2>&1
}

report_check() {
    load_os
    ready=0
    echo "System: ${PRETTY_NAME:-unknown}"
    if os_supported "${ID:-}" "${ID_LIKE:-}" "${NAME:-}"; then
        echo "Supported: yes (LMDE, Debian, Ubuntu, and their derivatives)"
    else
        echo "Supported: no. Connectite supports LMDE, Debian, Ubuntu, and their derivatives."
        ready=1
    fi
    missing=""
    for pkg in $PACKAGES; do
        if package_installed "$pkg"; then
            echo "Package $pkg: installed"
        else
            echo "Package $pkg: missing"
            missing="$missing $pkg"
            ready=1
        fi
    done
    if polkit_installed; then
        echo "Package polkit: installed"
    else
        echo "Package polkit: missing (polkitd or policykit-1)"
        missing="$missing polkitd"
        ready=1
    fi
    if python_ok; then
        echo "Python GTK: ready"
    else
        echo "Python GTK: missing"
        ready=1
    fi
    for tool in nmcli ip iw; do
        if tool_ok "$tool"; then
            echo "Command $tool: found"
        else
            echo "Command $tool: missing"
            ready=1
        fi
    done
    if [ -n "$missing" ]; then
        echo "Install the missing packages with: sudo ./install.sh"
    fi
    return "$ready"
}

install_packages() {
    export DEBIAN_FRONTEND=noninteractive
    apt-get update
    if apt-get install -y $PACKAGES polkitd; then
        return 0
    fi
    apt-get install -y $PACKAGES policykit-1
}

install_files() {
    mode=$1
    prefix=$2
    target_home=$3
    share="$prefix/share/$APP_ID"
    bin="$prefix/bin/$APP_ID"
    apps="$prefix/share/applications"
    icons="$prefix/share/icons/hicolor/scalable/apps"
    doc="$prefix/share/doc/$APP_ID"

    install -d "$share" "$prefix/bin" "$apps" "$icons" "$doc"
    install -m 0644 "$ROOT/backend.py" "$share/backend.py"
    install -m 0755 "$ROOT/connectite.py" "$share/connectite.py"
    install -m 0644 "$ROOT/ipv6dhcp.py" "$share/ipv6dhcp.py"
    install -m 0644 "$ROOT/qr.py" "$share/qr.py"
    install -m 0644 "$ROOT/com.owenbrady.connectite.policy" "$share/com.owenbrady.connectite.policy"
    install -m 0644 "$ROOT/connectite.svg" "$share/connectite.svg"
    install -m 0644 "$ROOT/help.txt" "$share/help.txt"
    if [ "$mode" = "system" ]; then
        install -D -m 0755 "$ROOT/ipv6dhcp.py" "$prefix/libexec/connectite-ipv6-dhcp"
        install -D -m 0644 "$ROOT/com.owenbrady.connectite.policy" \
            /usr/share/polkit-1/actions/com.owenbrady.connectite.policy
    fi
    install -m 0644 "$ROOT/README.md" "$doc/README.md"
    install -m 0644 "$ROOT/connectite.svg" "$icons/connectite.svg"

    cat > "$bin" << EOF
#!/bin/sh
exec /usr/bin/python3 "$share/connectite.py" "\$@"
EOF
    chmod 0755 "$bin"

    cat > "$apps/connectite.desktop" << EOF
[Desktop Entry]
Version=$DESKTOP_VERSION
Type=Application
Name=Connectite
GenericName=Easy software router
Comment=Easy software router for Debian and Ubuntu
Exec=$bin
Icon=$share/connectite.svg
Terminal=false
Categories=Network;
Keywords=hotspot;ethernet;dhcp;share;router;wifi;
StartupNotify=true
EOF

    if [ -n "$target_home" ] && [ -d "$target_home/Desktop" ]; then
        shortcut="$target_home/Desktop/Connectite.desktop"
        rm -f "$target_home/Desktop/Connectite for Linux.desktop"
        cp "$apps/connectite.desktop" "$shortcut"
        chmod 0755 "$shortcut"
        if [ "$mode" = "system" ] && [ -n "${SUDO_USER:-}" ]; then
            chown "${SUDO_USER}:${SUDO_USER}" "$shortcut" || true
            sudo -u "$SUDO_USER" gio set "$shortcut" metadata::trusted true >/dev/null 2>&1 || true
        else
            gio set "$shortcut" metadata::trusted true >/dev/null 2>&1 || true
        fi
    fi

    if [ -n "$target_home" ]; then
        rm -f \
            "$target_home/.local/share/applications/subnetlinux.desktop" \
            "$target_home/.local/share/applications/internet-share.desktop" \
            "$target_home/Desktop/subnetlinux.desktop" \
            "$target_home/Desktop/Internet Share.desktop"
        if [ "$mode" = "system" ]; then
            rm -f \
                "$target_home/.local/bin/connectite" \
                "$target_home/.local/share/applications/connectite.desktop" \
                "$target_home/.local/share/icons/hicolor/scalable/apps/connectite.svg"
            rm -rf \
                "$target_home/.local/share/connectite" \
                "$target_home/.local/share/doc/connectite"
            if command -v update-desktop-database >/dev/null 2>&1 && [ -d "$target_home/.local/share/applications" ]; then
                update-desktop-database "$target_home/.local/share/applications" >/dev/null 2>&1 || true
            fi
        fi
    fi

    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database "$apps" >/dev/null 2>&1 || true
    fi
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
        gtk-update-icon-cache -f "$prefix/share/icons/hicolor" >/dev/null 2>&1 || true
    fi

    echo "Connectite for Linux is installed."
    echo "Open Connectite from the application menu, or run: $bin"
    echo "Press Help in the window for sharing, encryption, and frequency."
}

case "${1:-}" in
    "") MODE=system ;;
    --user) MODE=user ;;
    --check) MODE=check ;;
    --test-os)
        if os_supported "${2:-}" "${3:-}" "${4:-}"; then
            echo yes
            exit 0
        fi
        echo no
        exit 1
        ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 1 ;;
esac

if [ "$MODE" = "check" ]; then
    report_check
    exit $?
fi

if [ "$MODE" = "system" ] && [ "$(id -u)" -ne 0 ]; then
    exec sudo -- "$ROOT/install.sh"
fi

load_os
if ! os_supported "${ID:-}" "${ID_LIKE:-}" "${NAME:-}"; then
    echo "This installer supports LMDE, Debian, Ubuntu, and their derivatives." >&2
    echo "This system reports: ${PRETTY_NAME:-unknown}." >&2
    exit 1
fi

if [ "$MODE" = "system" ]; then
    install_packages
    if ! report_check; then
        echo "Some required packages are still missing." >&2
        exit 1
    fi
    PREFIX=/usr
    TARGET_HOME=${HOME}
    if [ -n "${SUDO_USER:-}" ]; then
        TARGET_HOME=$(getent passwd "$SUDO_USER" | cut -d: -f6)
    fi
else
    if ! report_check; then
        echo "Packages are missing. Run ./install.sh so they can be installed." >&2
        exit 1
    fi
    PREFIX=${HOME}/.local
    TARGET_HOME=${HOME}
fi

install_files "$MODE" "$PREFIX" "$TARGET_HOME"

