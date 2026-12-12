#!/usr/bin/env python3
"""The window where you pick the WAN, the LAN, and start sharing.

Pick the WAN and the LAN, set the ranges and DNS, pin a device, and start
or stop sharing. The WAN can be Wi-Fi, Ethernet, a USB Android phone, or
no internet. The LAN is an Ethernet adapter or a Wi-Fi broadcast. Closing
while sharing hides the window in the tray when a tray icon is visible,
otherwise it exits; Quit stops sharing and exits. Update installs the latest
release from GitHub.
By Owen Brady.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import urllib.request
from pathlib import Path

_APP_ROOT = str(Path(__file__).resolve().parent)
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

try:
    import qr
except ImportError:
    qr = None

from backend import (
    ADDRESS_PRESETS,
    BAND_24,
    BAND_5,
    DNS_OPTIONS,
    IPV6_PRESETS,
    LOCAL_WAN,
    POOL_OPTIONS,
    SETTINGS_PATH,
    Backend,
    ShareError,
    _write_dhcp6_error,
    apply_saved,
    effective_ipv6_mode,
    ensure_dhcp6,
    ensure_router,
    load_settings,
    network_preview,
    normalize_lan_name,
    normalize_reservations,
    save_settings,
    stop_router,
)

SECURITY_OPTIONS = (
    ("wpa2", "WPA2 Personal"),
    ("wpa3", "WPA3 Personal"),
    ("owe", "Enhanced Open"),
    ("open", "Open"),
)
BAND_OPTIONS = (
    ("auto", "Automatic"),
    ("bg", "2.4 GHz"),
    ("a", "5 GHz"),
)

APP_NAME = "Connectite for Linux"
APP_DESCRIPTION = "Easy software router for Debian and Ubuntu"
LAUNCHER_NAME = "Connectite"
APP_AUTHOR = "Owen Brady"
APP_VERSION = "1.3.15"
APP_DIR = Path(__file__).resolve().parent
DESKTOP_NAME = "connectite.desktop"
AUTOSTART_DIR = Path.home() / ".config" / "autostart"
RELEASE_API = "https://api.github.com/repos/owenjbrady/connectite/releases/latest"
RELEASE_HOSTS = frozenset(
    {
        "api.github.com",
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "github-releases.githubusercontent.com",
    }
)
MAX_RELEASE_BYTES = 20 * 1024 * 1024
USER_RELEASE_FILES = (
    "backend.py",
    "connectite.py",
    "ipv6dhcp.py",
    "qr.py",
    "help.txt",
    "connectite.svg",
)


class UpdateError(Exception):
    pass


def parse_version(text):
    raw = str(text).strip()
    if raw[:1] in {"v", "V"}:
        raw = raw[1:]
    if not raw:
        return ()
    parts = []
    for piece in raw.split("."):
        if not piece.isdigit():
            return ()
        parts.append(int(piece))
    return tuple(parts)


def version_is_newer(latest, current):
    new = parse_version(latest)
    old = parse_version(current)
    if not new or not old:
        return False
    width = max(len(new), len(old))
    new = new + (0,) * (width - len(new))
    old = old + (0,) * (width - len(old))
    return new > old


def release_url_allowed(url):
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or parsed.username or parsed.password or host not in RELEASE_HOSTS:
        return False
    if host == "api.github.com":
        return parsed.path == "/repos/owenjbrady/connectite/releases/latest"
    if host == "github.com":
        prefix = "/owenjbrady/connectite/releases/download/v"
        name = parsed.path.rsplit("/", 1)[-1]
        return parsed.path.startswith(prefix) and name.startswith("connectite_") and name.endswith("_all.deb")
    return parsed.path.startswith("/")


def release_deb(payload):
    tag = str(payload.get("tag_name") or "")
    version = tag[1:] if tag.startswith(("v", "V")) else tag
    if not parse_version(version):
        return "", ""
    expected = f"connectite_{version}_all.deb"
    for asset in payload.get("assets") or []:
        if not isinstance(asset, dict) or asset.get("name") != expected:
            continue
        url = str(asset.get("browser_download_url") or "")
        if release_url_allowed(url) and url.endswith("/" + expected):
            return version, url
    return version, ""


def install_mode(app_dir=None):
    folder = Path(app_dir or APP_DIR).resolve()
    if (folder / ".git").exists():
        return "source"
    if folder.name != "connectite" or folder.parent.name != "share":
        return "source"
    prefix = folder.parent.parent
    try:
        prefix.resolve().relative_to(Path.home().resolve())
    except ValueError:
        return "system"
    return "user"


def _release_opener():
    class Redirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if not release_url_allowed(newurl):
                raise UpdateError("The download moved to an unexpected address.")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    return urllib.request.build_opener(Redirect)


def _read_limited(response, limit):
    chunks = []
    total = 0
    while True:
        block = response.read(64 * 1024)
        if not block:
            break
        total += len(block)
        if total > limit:
            raise UpdateError("The download is larger than expected.")
        chunks.append(block)
    return b"".join(chunks)


def fetch_latest_release():
    if not release_url_allowed(RELEASE_API):
        raise UpdateError("The update address is not allowed.")
    request = urllib.request.Request(
        RELEASE_API,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"Connectite/{APP_VERSION}",
        },
    )
    try:
        with _release_opener().open(request, timeout=30) as response:
            raw = _read_limited(response, 1024 * 1024)
    except UpdateError:
        raise
    except Exception as exc:
        raise UpdateError("Couldn't reach GitHub.") from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise UpdateError("GitHub sent a response Connectite couldn't read.") from exc
    version, url = release_deb(payload)
    if not version or not url:
        raise UpdateError("The latest release has no package to install.")
    return version, url


def download_release(url, dest):
    if not release_url_allowed(url):
        raise UpdateError("The download address is not allowed.")
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/octet-stream",
            "User-Agent": f"Connectite/{APP_VERSION}",
        },
    )
    try:
        with _release_opener().open(request, timeout=60) as response:
            data = _read_limited(response, MAX_RELEASE_BYTES)
    except UpdateError:
        raise
    except Exception as exc:
        raise UpdateError("Couldn't download the release.") from exc
    if not data.startswith(b"!<arch>\n"):
        raise UpdateError("The download is not a package.")
    dest.write_bytes(data)
    os.chmod(dest, 0o644)


def _tool(name):
    found = shutil.which(name)
    if not found:
        raise UpdateError(f"{name} is not installed.")
    return found


def extract_deb(deb_path, dest):
    completed = subprocess.run(
        [_tool("dpkg-deb"), "-x", str(deb_path), str(dest)],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        raise UpdateError("Couldn't open the package.")


def _regular_file(root, path):
    if path.is_symlink():
        raise UpdateError("The package contains a link Connectite won't follow.")
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise UpdateError("The package contains a file outside itself.") from exc
    if not path.is_file():
        raise UpdateError("The release is missing a file.")
    return path.read_bytes()


def _replace_file(dest, data, mode):
    dest.parent.mkdir(parents=True, exist_ok=True)
    temporary = dest.with_name(dest.name + ".new")
    temporary.write_bytes(data)
    os.chmod(temporary, mode)
    os.replace(temporary, dest)


def apply_user_files(extracted, prefix, home=None):
    root = Path(extracted)
    share_src = root / "usr" / "share" / "connectite"
    if not share_src.is_dir() or share_src.is_symlink():
        raise UpdateError("The release is missing application files.")
    prefix = Path(prefix)
    share = prefix / "share" / "connectite"
    names = list(USER_RELEASE_FILES)
    seen = set(names)
    for entry in sorted(share_src.iterdir()):
        if entry.name not in seen and (entry.is_symlink() or not entry.is_dir()):
            names.append(entry.name)
            seen.add(entry.name)
    staged = []
    for name in names:
        data = _regular_file(root, share_src / name)
        mode = 0o755 if name == "connectite.py" else 0o644
        staged.append((name, data, mode))
    for name, data, mode in staged:
        _replace_file(share / name, data, mode)
    policy = root / "usr" / "share" / "polkit-1" / "actions" / "com.owenbrady.connectite.policy"
    if policy.exists() or policy.is_symlink():
        _replace_file(share / policy.name, _regular_file(root, policy), 0o644)
    readme = _regular_file(root, root / "usr" / "share" / "doc" / "connectite" / "README.md")
    _replace_file(prefix / "share" / "doc" / "connectite" / "README.md", readme, 0o644)
    icon = _regular_file(root, share_src / "connectite.svg")
    _replace_file(prefix / "share" / "icons" / "hicolor" / "scalable" / "apps" / "connectite.svg", icon, 0o644)
    script = share / "connectite.py"
    _replace_file(
        prefix / "bin" / "connectite",
        f'#!/bin/sh\nexec /usr/bin/python3 "{script}" "$@"\n'.encode(),
        0o755,
    )
    # Desktop Entry Version is the file spec, not the app version.
    desktop = f"""[Desktop Entry]
Version=1.0
Type=Application
Name={LAUNCHER_NAME}
GenericName=Easy software router
Comment={APP_DESCRIPTION}
Exec={prefix / "bin" / "connectite"}
Icon={share / "connectite.svg"}
Terminal=false
Categories=Network;
Keywords=hotspot;ethernet;dhcp;share;router;wifi;
StartupNotify=true
"""
    _replace_file(prefix / "share" / "applications" / DESKTOP_NAME, desktop.encode(), 0o644)
    home = Path(home) if home is not None else Path.home()
    desktop_dir = home / "Desktop"
    if desktop_dir.is_dir():
        shortcut = desktop_dir / "Connectite.desktop"
        _replace_file(shortcut, desktop.encode(), 0o755)
        old = desktop_dir / "Connectite for Linux.desktop"
        if old.exists():
            old.unlink()
        if shutil.which("gio"):
            subprocess.run(
                ["gio", "set", str(shortcut), "metadata::trusted", "true"],
                check=False,
                capture_output=True,
                text=True,
            )


def system_install_command(deb_path):
    return [_tool("pkexec"), _tool("apt-get"), "install", "-y", str(deb_path)]


def install_system_release(deb_path):
    os.chmod(deb_path, 0o644)
    completed = subprocess.run(
        system_install_command(deb_path),
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode in {126, 127}:
        raise UpdateError("The update was cancelled.")
    if completed.returncode != 0:
        lines = (completed.stderr or completed.stdout or "").strip().splitlines()
        detail = lines[-1][:240] if lines else "apt-get failed."
        raise UpdateError(f"The package didn't install. {detail}")


def install_release(url, mode, prefix=None, home=None):
    if mode == "source":
        raise UpdateError("This window is running from the source folder. Update works from the installed Connectite.")
    if mode not in {"user", "system"}:
        raise UpdateError("This copy of Connectite can't update itself.")
    temporary = Path(tempfile.mkdtemp(prefix="connectite-update-"))
    try:
        deb = temporary / "connectite.deb"
        download_release(url, deb)
        if mode == "user":
            extracted = temporary / "files"
            extracted.mkdir()
            extract_deb(deb, extracted)
            target = Path(prefix) if prefix is not None else APP_DIR.parent.parent
            apply_user_files(extracted, target, home=home)
        else:
            install_system_release(deb)
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def relaunch():
    script = str(APP_DIR / "connectite.py")
    os.execv(sys.executable, [sys.executable, script])


def set_autostart(enabled):
    path = AUTOSTART_DIR / DESKTOP_NAME
    if not enabled:
        path.unlink(missing_ok=True)
        return
    AUTOSTART_DIR.mkdir(parents=True, exist_ok=True)
    script = APP_DIR / "connectite.py"
    path.write_text(
        f"""[Desktop Entry]
Type=Application
Name={LAUNCHER_NAME}
Comment={APP_DESCRIPTION}
Exec={sys.executable} {script} --start
X-GNOME-Autostart-enabled=true
NoDisplay=true
"""
    )


def portrait_window_size(screen_width, screen_height, margin=8, frame=0):
    """Largest portrait size that fits the usable screen.

    The window manager may still shorten the height. Callers then narrow the
    width so the window stays portrait and on screen.
    """
    width_room = max(1, int(screen_width) - margin * 2)
    height_room = max(1, int(screen_height) - margin * 2 - frame)
    if height_room > width_room:
        return width_room, height_room
    return min(width_room, max(1, height_room - 16)), height_room


def _with_chipset(label, device):
    chip = (device.get("chipset") or "").strip()
    if not chip or chip.lower() in label.lower():
        return label
    return f"{label} · {chip}"


def target_label(device):
    if device["type"] == "wifi":
        label = f"Wi-Fi hotspot ({device['iface']})"
    else:
        label = f"Ethernet ({device['iface']})"
    return _with_chipset(label, device)


def source_label(device):
    chip = (device.get("chipset") or "").strip()
    if device.get("phone"):
        base = "Android phone"
        if device.get("phone_name"):
            base = f"{base} · {device['phone_name']}"
    elif device["type"] == "wifi":
        parts = ["Wi-Fi"]
        if chip:
            parts.append(chip)
        parts.append(device["ssid"] or device["connection"] or device["iface"])
        if device.get("freq"):
            parts.append(device["freq"])
        base = " · ".join(parts)
        chip = ""
    else:
        base = f"Ethernet · {device['iface']}"
    if chip and chip.lower() not in base.lower():
        base = f"{base} · {chip}"
    if device["ipv4"]:
        return f"{base} · {device['ipv4']}"
    return base


class ShareWindow:
    def __init__(self, app):
        import gi

        gi.require_version("Gtk", "3.0")
        from gi.repository import Gdk, GLib, Gtk

        self.Gdk = Gdk
        self.GLib = GLib
        self.Gtk = Gtk
        self.backend = Backend()
        self.settings = load_settings()
        self._busy = False
        self._quitting = False
        self._mode = ""
        self._job = 0
        self._helper_job = 0
        self._helpers_pending = False
        self._refreshing = False
        self._sharing = False
        self._dhcp6_attempted = False
        self.tray = None
        self.tray_start = None
        self.tray_stop = None
        self.tray_update = None
        self.tray_quit = None
        self.update_button = None
        self._source_ids = []
        self._target_ids = []


        self.window = Gtk.ApplicationWindow(application=app, title=APP_NAME)
        self._fitted = False
        self._fit_portrait()
        self.window.connect("map-event", self._on_map_fit)
        self.window.connect("delete-event", self._on_close)
        self.window.connect("window-state-event", self._on_window_state)
        self.window.set_icon_name("network-workgroup")
        icon = APP_DIR / "connectite.svg"
        if icon.exists():
            try:
                self.window.set_icon_from_file(str(icon))
            except Exception:
                pass

        header = Gtk.HeaderBar()
        header.set_show_close_button(True)
        header.set_title(APP_NAME)
        header.set_subtitle("Not sharing")
        about = Gtk.Button.new_from_icon_name("help-about-symbolic", Gtk.IconSize.BUTTON)
        about.set_tooltip_text("About")
        about.connect("clicked", self._on_about)
        header.pack_end(about)
        self.quit_button = Gtk.Button(label="Quit")
        self.quit_button.set_tooltip_text("Stop sharing and close Connectite")
        self.quit_button.connect("clicked", self._quit)
        header.pack_end(self.quit_button)
        self.help_button = Gtk.Button(label="Help")
        self.help_button.set_tooltip_text("How the WAN and the LAN work")
        self.help_button.connect("clicked", self._on_help)
        header.pack_end(self.help_button)
        self.update_button = Gtk.Button(label="Update")
        self.update_button.set_tooltip_text("Download the latest Connectite from GitHub")
        self.update_button.connect("clicked", self._on_update)
        header.pack_end(self.update_button)
        self.header = header
        self.window.set_titlebar(header)

        css = Gtk.CssProvider()
        css.load_from_data(
            b"""
            .share-button { padding: 8px 20px; font-weight: 700; }
            .status-panel {
                background-color: alpha(@theme_fg_color, 0.06);
                border-radius: 8px;
                padding: 12px;
            }
            """
        )
        Gtk.StyleContext.add_provider_for_screen(
            self.window.get_screen(),
            css,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        root.set_margin_top(12)
        root.set_margin_bottom(12)
        root.set_margin_start(14)
        root.set_margin_end(14)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_propagate_natural_height(False)
        scroller.add(root)
        self.scroller = scroller
        self.window.add(scroller)

        self.info = Gtk.InfoBar()
        self.info.set_message_type(Gtk.MessageType.ERROR)
        self.info.set_show_close_button(True)
        self.info.set_revealed(False)
        self.info_label = Gtk.Label(xalign=0)
        self.info_label.set_line_wrap(True)
        self.info.get_content_area().add(self.info_label)
        self.info.connect("response", lambda *_: self.info.hide())
        self.info.set_no_show_all(True)
        root.pack_start(self.info, False, False, 0)

        self.source_combo = Gtk.ComboBoxText()
        self.source_combo.connect("changed", self._update_network)
        root.pack_start(self._section("WAN", self.source_combo), False, False, 0)
        self.source_hint = self._hint(
            "The connection this computer already has. Devices on the LAN reach the internet through it."
        )
        root.pack_start(self.source_hint, False, False, 0)

        self.target_combo = Gtk.ComboBoxText()
        self.target_combo.connect("changed", lambda *_: self._sync_mode())
        root.pack_start(self._section("LAN", self.target_combo), False, False, 0)
        root.pack_start(
            self._hint(
                "The network Connectite creates. Other devices use this Ethernet adapter, or join the Wi-Fi broadcast."
            ),
            False,
            False,
            0,
        )

        self.hotspot_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.hotspot_box.pack_start(self._title("Broadcast network"), False, False, 0)
        self.hotspot_box.pack_start(
            self._hint(
                "Shown when the LAN is Wi-Fi. Use a different adapter for the WAN, usually Ethernet."
            ),
            False,
            False,
            0,
        )
        self.ssid_entry = Gtk.Entry()
        self.ssid_entry.set_text(self.settings.get("ssid") or "Connectite")
        self.ssid_entry.set_placeholder_text("Network name")
        self.hotspot_box.pack_start(self._section("Network name", self.ssid_entry), False, False, 0)
        self.hotspot_security = self._choice_combo(
            SECURITY_OPTIONS, self.settings.get("security"), "wpa2"
        )
        self.hotspot_security.connect("changed", self._on_hotspot_security)
        self.hotspot_box.pack_start(
            self._section("Encryption", self.hotspot_security), False, False, 0
        )
        self.hotspot_band = self._choice_combo(BAND_OPTIONS, self.settings.get("band"), "auto")
        self.hotspot_band.connect("changed", self._on_hotspot_band)
        self.hotspot_box.pack_start(self._section("Frequency", self.hotspot_band), False, False, 0)
        self.hotspot_channel = Gtk.ComboBoxText()
        self._refill_channels(
            self.hotspot_channel,
            self.hotspot_band.get_active_id(),
            str(self.settings.get("channel") or "0"),
        )
        self.hotspot_box.pack_start(self._section("Channel", self.hotspot_channel), False, False, 0)
        self.pass_entry = Gtk.Entry()
        self.pass_entry.set_text(self.settings.get("password") or "")
        self.pass_entry.set_visibility(True)
        self.pass_entry.set_placeholder_text("Password, at least 8 characters")
        self.pass_entry.set_icon_from_icon_name(
            Gtk.EntryIconPosition.SECONDARY, "view-conceal-symbolic"
        )
        self.pass_entry.connect("icon-press", self._toggle_password)
        self.pass_row = self._section("Hotspot password", self.pass_entry)
        self.hotspot_box.pack_start(self.pass_row, False, False, 0)
        qr_row = self.Gtk.Box()
        self.qr_button = self.Gtk.Button(label="Show Wi-Fi QR")
        self.qr_button.connect("clicked", lambda *_: self._show_wifi_qr())
        qr_row.pack_end(self.qr_button, False, False, 0)
        self.hotspot_box.pack_start(qr_row, False, False, 0)
        # Shown only while Share over is a Wi-Fi adapter. show_all skips it.
        self.hotspot_box.set_no_show_all(True)

        self.warn_label = self._hint("")
        self.warn_label.get_style_context().add_class("warning")
        root.pack_start(self.warn_label, False, False, 0)

        self.button = Gtk.Button(label="Start sharing")
        self.button.get_style_context().add_class("suggested-action")
        self.button.get_style_context().add_class("share-button")
        self.button.connect("clicked", self._on_button)
        root.pack_start(self.button, False, False, 0)
        root.pack_start(self.hotspot_box, False, False, 0)

        options = Gtk.Box(spacing=16)
        self.ipv4_check = Gtk.CheckButton.new_with_label("IPv4 and DHCP")
        self.ipv4_check.set_active(bool(self.settings.get("ipv4", True)))
        self.ipv4_check.set_tooltip_text("Give devices an address and share the internet connection.")
        self.ipv4_check.connect("toggled", self._update_network)
        self.ipv6_check = Gtk.CheckButton.new_with_label("IPv6 and DHCP")
        self.ipv6_check.set_active(bool(self.settings.get("ipv6", True)))
        self.ipv6_check.set_tooltip_text(
            "Announce an IPv6 prefix, give devices an address with DHCP, "
            "and give a router a prefix for its own network."
        )
        self.ipv6_check.connect("toggled", self._update_network)
        options.pack_start(self.ipv4_check, False, False, 0)
        options.pack_start(self.ipv6_check, False, False, 0)
        root.pack_start(self._section("Sharing", options), False, False, 0)

        saved_address = self.settings.get("address") or "10.42.0.1/24"
        preset_ids = {item_id for item_id, _label in ADDRESS_PRESETS if item_id != "custom"}
        address_id = saved_address if saved_address in preset_ids else "custom"
        self.address_choice = self._choice_combo(ADDRESS_PRESETS, address_id, "10.42.0.1/24")
        self.address_choice.connect("changed", self._update_network)
        self.address_entry = Gtk.Entry()
        self.address_entry.set_text(saved_address)
        self.address_entry.set_placeholder_text("10.42.0.1/24")
        self.address_entry.connect("changed", self._update_network)
        self.address_row = self._section("Custom address", self.address_entry)
        self.pool_choice = self._choice_combo(POOL_OPTIONS, self.settings.get("dhcp_pool"), "standard")
        self.pool_choice.connect("changed", self._update_network)
        pool_row = Gtk.Box(spacing=8)
        self.dhcp_start = Gtk.Entry()
        self.dhcp_start.set_placeholder_text("10.42.0.10")
        self.dhcp_start.set_text(self.settings.get("dhcp_start") or "")
        self.dhcp_start.connect("changed", self._update_network)
        self.dhcp_end = Gtk.Entry()
        self.dhcp_end.set_placeholder_text("10.42.0.50")
        self.dhcp_end.set_text(self.settings.get("dhcp_end") or "")
        self.dhcp_end.connect("changed", self._update_network)
        pool_row.pack_start(self.dhcp_start, True, True, 0)
        pool_row.pack_start(self.dhcp_end, True, True, 0)
        self.pool_custom_row = self._section("DHCP addresses", pool_row)
        self.dns_choice = self._choice_combo(DNS_OPTIONS, self.settings.get("dns"), "auto")
        self.dns_choice.connect("changed", self._update_network)
        self.dns_entry = Gtk.Entry()
        self.dns_entry.set_text(self.settings.get("dns_custom") or "")
        self.dns_entry.set_placeholder_text("1.1.1.1, 2606:4700:4700::1111")
        self.dns_entry.connect("changed", self._update_network)
        self.dns_row = self._section("Custom DNS", self.dns_entry)
        self.network_hint = self._hint("")
        self.network_hint.set_selectable(True)
        expander = Gtk.Expander(label="IP range and DNS")
        expander.set_expanded(True)
        network_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        network_box.set_margin_top(6)
        self.ipv4_range_row = self._section("IPv4 range", self.address_choice)
        self.ipv4_pool_row = self._section("IPv4 DHCP pool", self.pool_choice)
        network_box.pack_start(self.ipv4_range_row, False, False, 0)
        network_box.pack_start(self.address_row, False, False, 0)
        network_box.pack_start(self.ipv4_pool_row, False, False, 0)
        network_box.pack_start(self.pool_custom_row, False, False, 0)
        saved_v6 = self.settings.get("ipv6_prefix") or "auto"
        v6_ids = {item_id for item_id, _label in IPV6_PRESETS}
        if saved_v6 not in v6_ids:
            saved_v6 = "custom"
        self.ipv6_choice = self._choice_combo(IPV6_PRESETS, saved_v6, "auto")
        self.ipv6_choice.connect("changed", self._update_network)
        self.ipv6_entry = Gtk.Entry()
        self.ipv6_entry.set_text(self.settings.get("ipv6_address") or "")
        self.ipv6_entry.set_placeholder_text("fd42:4242:4242::1/64")
        self.ipv6_entry.connect("changed", self._update_network)
        self.ipv6_row = self._section("Custom IPv6 prefix", self.ipv6_entry)
        self.ipv6_pool = self._choice_combo(POOL_OPTIONS, self.settings.get("ipv6_pool"), "standard")
        self.ipv6_pool.connect("changed", self._update_network)
        ipv6_pool_row = Gtk.Box(spacing=8)
        self.ipv6_start = Gtk.Entry()
        self.ipv6_start.set_placeholder_text("::100")
        self.ipv6_start.set_text(self.settings.get("ipv6_start") or "")
        self.ipv6_start.connect("changed", self._update_network)
        self.ipv6_end = Gtk.Entry()
        self.ipv6_end.set_placeholder_text("::1ff")
        self.ipv6_end.set_text(self.settings.get("ipv6_end") or "")
        self.ipv6_end.connect("changed", self._update_network)
        ipv6_pool_row.pack_start(self.ipv6_start, True, True, 0)
        ipv6_pool_row.pack_start(self.ipv6_end, True, True, 0)
        self.ipv6_pool_row = self._section("IPv6 DHCP addresses", ipv6_pool_row)
        self.ipv6_range_row = self._section("IPv6 range", self.ipv6_choice)
        self.ipv6_pool_section = self._section("IPv6 DHCP pool", self.ipv6_pool)
        self.dns_section = self._section("DNS", self.dns_choice)
        network_box.pack_start(self.ipv6_range_row, False, False, 0)
        network_box.pack_start(self.ipv6_row, False, False, 0)
        network_box.pack_start(self.ipv6_pool_section, False, False, 0)
        network_box.pack_start(self.ipv6_pool_row, False, False, 0)
        network_box.pack_start(self.dns_section, False, False, 0)
        network_box.pack_start(self.dns_row, False, False, 0)
        network_box.pack_start(self.network_hint, False, False, 0)
        network_box.pack_start(
            self._hint(
                "Used the next time sharing starts. A share that is already running keeps its current IPv4 range, IPv6 range, and DNS. "
                "From the internet connection gives devices a public IPv6 prefix. A chosen IPv6 range is a private network."
            ),
            False,
            False,
            0,
        )
        expander.add(network_box)
        root.pack_start(expander, False, False, 0)

        self.autostart = Gtk.CheckButton.new_with_label("Start sharing when I log in")
        self.autostart.set_active(bool(self.settings.get("autostart")))
        self.autostart.connect("toggled", self._on_autostart)
        root.pack_start(self.autostart, False, False, 0)

        self.stay_awake = Gtk.CheckButton.new_with_label("Stay awake while routing")
        self.stay_awake.set_active(bool(self.settings.get("stay_awake", True)))
        self.stay_awake.set_tooltip_text(
            "Keep this computer awake, including with the lid closed, until sharing stops. "
            "Closing the window leaves it awake."
        )
        self.stay_awake.connect("toggled", self._on_stay_awake)
        root.pack_start(self.stay_awake, False, False, 0)

        self.status_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.status_panel.get_style_context().add_class("status-panel")
        self.status_title = Gtk.Label(xalign=0)
        self.status_title.set_markup("<b>Not sharing</b>")
        self.status_body = Gtk.Label(xalign=0)
        self.status_body.set_line_wrap(True)
        self.status_body.set_selectable(True)
        self.status_panel.pack_start(self.status_title, False, False, 0)
        self.status_panel.pack_start(self.status_body, False, False, 0)
        self.page_link = self.Gtk.LinkButton.new_with_label("http://connectite.lan:53902/", "Open status page")
        self.page_link.set_halign(self.Gtk.Align.START)
        self.page_link.set_no_show_all(True)
        self.page_link.hide()
        self.status_panel.pack_start(self.page_link, False, False, 0)
        root.pack_start(self.status_panel, False, False, 0)

        root.pack_start(self._title("Connected devices"), False, False, 0)
        self.store = Gtk.ListStore(str, str, str, str)
        tree = Gtk.TreeView(model=self.store)
        tree.set_headers_visible(True)
        for index, title in enumerate(("Device", "Address", "MAC")):
            column = Gtk.TreeViewColumn(title, Gtk.CellRendererText(), text=index)
            column.set_resizable(True)
            column.set_expand(index == 1)
            tree.append_column(column)
        tree.get_selection().connect("changed", self._on_client_selected)
        self.tree = tree
        self.empty_clients = self._hint("No devices yet. Plug the router into its WAN port.")
        client_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        client_box.pack_start(tree, False, False, 0)
        client_box.pack_start(self.empty_clients, False, False, 0)
        self.pin_name = Gtk.Entry()
        self.pin_name.set_placeholder_text("Name, such as asus")
        self.pin_ip = Gtk.Entry()
        self.pin_ip.set_placeholder_text("10.42.0.50")
        self.pin_mac = Gtk.Entry()
        self.pin_mac.set_placeholder_text("02:11:22:33:44:55")
        self.pin_button = Gtk.Button(label="Pin")
        self.pin_button.connect("clicked", self._on_pin)
        self.unpin_button = Gtk.Button(label="Remove")
        self.unpin_button.connect("clicked", self._on_unpin)
        pin_edit = Gtk.Box(spacing=6)
        pin_edit.pack_start(self.pin_name, True, True, 0)
        pin_edit.pack_start(self.pin_ip, True, True, 0)
        pin_edit.pack_start(self.pin_mac, True, True, 0)
        pin_edit.pack_start(self.pin_button, False, False, 0)
        pin_edit.pack_start(self.unpin_button, False, False, 0)
        self.pin_list = self._hint("No pinned addresses yet.")
        self.pin_list.set_selectable(True)
        client_box.pack_start(self._title("Pinned addresses"), False, False, 0)
        client_box.pack_start(
            self._hint("A pinned device keeps its address. The name works as asus.lan the next time sharing starts."),
            False,
            False,
            0,
        )
        client_box.pack_start(pin_edit, False, False, 0)
        client_box.pack_start(self.pin_list, False, False, 0)
        self._refresh_pins()
        root.pack_start(client_box, True, True, 0)
        self._pin_main_scroll(root)

        self.window.show_all()
        self.warn_label.hide()
        self._show_secret(self.pass_row, self.hotspot_security.get_active_id())
        self._update_network()
        self._refresh()
        from gi.repository import GLib

        self.GLib = GLib
        self._add_tray()
        GLib.timeout_add_seconds(3, self._refresh)

    def _title(self, text):
        label = self.Gtk.Label(xalign=0)
        label.set_markup(f"<b>{text}</b>")
        return label

    def _hint(self, text):
        label = self.Gtk.Label(label=text, xalign=0)
        label.set_line_wrap(True)
        label.get_style_context().add_class("dim-label")
        return label

    def _section(self, title, widget):
        box = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=4)
        box.pack_start(self._title(title), False, False, 0)
        box.pack_start(widget, False, False, 0)
        return box

    def _screen_workarea(self):
        display = self.Gdk.Display.get_default()
        if display is None or display.get_n_monitors() < 1:
            return None
        monitor = display.get_primary_monitor() or display.get_monitor(0)
        return monitor.get_workarea()

    def _fit_portrait(self):
        work = self._screen_workarea()
        if work is None:
            self.window.set_default_size(520, 900)
            return
        width, height = portrait_window_size(work.width, work.height)
        self.window.set_default_size(width, height)
        self.window.resize(width, height)
        self.window.move(work.x + max(0, (work.width - width) // 2), work.y)

    def _settle_portrait(self):
        """Stay portrait after the window manager shortens the height."""
        work = self._screen_workarea()
        if work is None:
            return False
        x, y = self.window.get_position()
        width, height = self.window.get_size()
        if y < work.y:
            y = work.y
        if y + height > work.y + work.height:
            height = max(1, work.y + work.height - y)
        width = min(width, max(1, work.x + work.width - x))
        if width >= height:
            width = max(360, height - 16)
            x = work.x + max(0, (work.width - width) // 2)
        else:
            x = min(max(work.x, x), work.x + max(0, work.width - width))
        self.window.resize(max(1, width), max(1, height))
        self.window.move(max(work.x, x), max(work.y, y))
        return False

    def _on_map_fit(self, *_args):
        if self._fitted:
            return False
        self._fitted = True
        self._fit_portrait()
        # Cinnamon applies its height cap after the first resize.
        self.GLib.timeout_add(400, self._settle_portrait)
        self.GLib.timeout_add(900, self._settle_portrait)
        return False

    def _chosen_address(self):
        choice = self.address_choice.get_active_id() or "custom"
        if choice == "custom":
            return self.address_entry.get_text().strip() or "10.42.0.1/24"
        return choice

    def _update_network(self, *_args):
        custom_address = (self.address_choice.get_active_id() or "") == "custom"
        custom_pool = (self.pool_choice.get_active_id() or "") == "custom"
        custom_dns = (self.dns_choice.get_active_id() or "") == "custom"
        custom_v6 = (self.ipv6_choice.get_active_id() or "") == "custom"
        custom_v6_pool = (self.ipv6_pool.get_active_id() or "") == "custom"
        self.address_row.set_visible(custom_address)
        self.pool_custom_row.set_visible(custom_pool)
        self.dns_row.set_visible(custom_dns)
        self.ipv6_row.set_visible(custom_v6)
        self.ipv6_pool_row.set_visible(custom_v6_pool)
        ipv4_on = self.ipv4_check.get_active()
        ipv6_on = self.ipv6_check.get_active()
        for widget in (
            self.ipv4_range_row,
            self.address_row,
            self.ipv4_pool_row,
            self.pool_custom_row,
        ):
            widget.set_sensitive(ipv4_on)
        for widget in (
            self.ipv6_range_row,
            self.ipv6_row,
            self.ipv6_pool_section,
            self.ipv6_pool_row,
        ):
            widget.set_sensitive(ipv6_on)
        dns_on = ipv4_on or ipv6_on
        self.dns_section.set_sensitive(dns_on)
        self.dns_row.set_sensitive(dns_on)
        self.network_hint.set_text(
            network_preview(
                self._chosen_address(),
                self.pool_choice.get_active_id() or "standard",
                self.dhcp_start.get_text(),
                self.dhcp_end.get_text(),
                self.dns_choice.get_active_id() or "auto",
                self.dns_entry.get_text(),
                effective_ipv6_mode(
                    self.ipv6_choice.get_active_id() or "auto",
                    self._selected(self.source_combo, getattr(self, "_source_ids", [])),
                ),
                self.ipv6_entry.get_text(),
                self.ipv6_pool.get_active_id() or "standard",
                self.ipv6_start.get_text(),
                self.ipv6_end.get_text(),
                ipv4_on=ipv4_on,
                ipv6_on=ipv6_on,
            )
        )

    def _pin_main_scroll(self, widget):
        widget.add_events(
            self.Gdk.EventMask.SCROLL_MASK | self.Gdk.EventMask.SMOOTH_SCROLL_MASK
        )
        widget.connect("scroll-event", self._scroll_main_only)
        if isinstance(widget, self.Gtk.Container):
            for child in widget.get_children():
                self._pin_main_scroll(child)

    def _scroll_main_only(self, _widget, event):
        # A combo or the device list would otherwise take the wheel.
        # Pass that same event to the window and consume it here.
        self.scroller.emit("scroll-event", event.copy())
        return True

    def _choice_combo(self, options, selected, default):
        combo = self.Gtk.ComboBoxText()
        for item_id, label in options:
            combo.append(item_id, label)
        if not combo.set_active_id(selected or default):
            combo.set_active_id(default)
        return combo

    def _refill_channels(self, combo, band, preferred=None):
        if preferred is None:
            preferred = combo.get_active_id() or "0"
        combo.remove_all()
        combo.append("0", "Automatic")
        numbers = []
        if band == "bg":
            numbers = sorted(BAND_24)
        elif band == "a":
            numbers = sorted(BAND_5)
        for number in numbers:
            combo.append(str(number), f"Channel {number}")
        if not combo.set_active_id(str(preferred)):
            combo.set_active(0)
        combo.set_sensitive(bool(numbers) and not self._sharing and not self._busy)

    def _show_secret(self, row, security):
        if security in {"open", "owe"}:
            row.hide()
        else:
            row.show()

    def _on_hotspot_security(self, combo):
        self._show_secret(self.pass_row, combo.get_active_id())

    def _on_hotspot_band(self, combo):
        self._refill_channels(self.hotspot_channel, combo.get_active_id())

    def _finish_channel(self, channel, band, hold):
        channel.set_sensitive((not hold) and band.get_active_id() in {"bg", "a"})

    def _show_wifi_qr(self):
        global qr
        if qr is None:
            try:
                import qr as qr_mod
                qr = qr_mod
            except ImportError:
                self._show_error("Wi-Fi QR support is unavailable. Run Update or reinstall Connectite.")
                return
        ssid = self.ssid_entry.get_text().strip() or "Connectite"
        security = self.hotspot_security.get_active_id() or "wpa2"
        password = self.pass_entry.get_text()
        if security in {"wpa2", "wpa3"} and len(password) < 8:
            self._show_error("Enter at least an 8-character hotspot password first.")
            return
        try:
            matrix = qr.encode_matrix(qr.wifi_payload(ssid, password, security))
        except ValueError as exc:
            self._show_error(str(exc))
            return
        size = len(matrix)
        scale = max(5, min(9, 260 // (size + 8)))
        dim = (size + 8) * scale
        dialog = self.Gtk.Dialog(
            title="Wi-Fi QR code",
            transient_for=self.window,
            modal=True,
        )
        dialog.add_button("Close", self.Gtk.ResponseType.CLOSE)
        dialog.set_resizable(False)
        area = self.Gtk.DrawingArea()
        area.set_size_request(dim, dim)

        def on_draw(_widget, cr):
            cr.set_source_rgb(1, 1, 1)
            cr.paint()
            cr.set_source_rgb(0, 0, 0)
            quiet = 4 * scale
            for r, row in enumerate(matrix):
                y0 = quiet + r * scale
                for c, dark in enumerate(row):
                    if dark:
                        cr.rectangle(quiet + c * scale, y0, scale, scale)
            cr.fill()
            return False

        area.connect("draw", on_draw)
        box = dialog.get_content_area()
        box.set_spacing(8)
        box.set_margin_top(12)
        box.set_margin_bottom(12)
        box.set_margin_start(12)
        box.set_margin_end(12)
        box.add(area)
        caption = self.Gtk.Label(label=f'Scan to join "{ssid}"')
        box.add(caption)
        dialog.show_all()
        dialog.run()
        dialog.destroy()

    def _on_about(self, *_args):
        dialog = self.Gtk.AboutDialog(transient_for=self.window, modal=True)
        dialog.set_program_name(APP_NAME)
        dialog.set_version(APP_VERSION)
        dialog.set_copyright("By Owen Brady")
        dialog.set_authors([APP_AUTHOR])
        icon = APP_DIR / "connectite.svg"
        if icon.exists():
            try:
                from gi.repository import GdkPixbuf

                dialog.set_logo(GdkPixbuf.Pixbuf.new_from_file_at_scale(str(icon), 128, 128, True))
            except Exception:
                pass
        for button in dialog.get_action_area().get_children():
            label = button.get_label() or ""
            if "licen" in label.lower():
                button.hide()
        dialog.run()
        dialog.destroy()

    def _help_text(self):
        path = APP_DIR / "help.txt"
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            return (
                f"{APP_NAME}\n{APP_DESCRIPTION}\nBy {APP_AUTHOR}\n\n"
                "Choose the WAN first, then the LAN, then start sharing."
            )

    def _help_dialog(self):
        dialog = self.Gtk.Dialog(
            title="Help",
            transient_for=self.window,
            modal=True,
        )
        dialog.add_button("Close", self.Gtk.ResponseType.CLOSE)
        dialog.set_default_size(520, 560)
        view = self.Gtk.TextView()
        view.set_editable(False)
        view.set_cursor_visible(False)
        view.set_wrap_mode(self.Gtk.WrapMode.WORD)
        view.set_left_margin(12)
        view.set_right_margin(12)
        view.set_top_margin(12)
        view.set_bottom_margin(12)
        view.get_buffer().set_text(self._help_text())
        scroll = self.Gtk.ScrolledWindow()
        scroll.set_policy(self.Gtk.PolicyType.NEVER, self.Gtk.PolicyType.AUTOMATIC)
        scroll.add(view)
        dialog.get_content_area().pack_start(scroll, True, True, 0)
        dialog.show_all()
        return dialog

    def _on_help(self, *_args):
        dialog = self._help_dialog()
        dialog.run()
        dialog.destroy()

    def _toggle_password(self, entry, _icon, _event):
        visible = not entry.get_visibility()
        entry.set_visibility(visible)
        entry.set_icon_from_icon_name(
            self.Gtk.EntryIconPosition.SECONDARY,
            "view-conceal-symbolic" if visible else "view-reveal-symbolic",
        )

    def _selected(self, combo, ids):
        index = combo.get_active()
        if index < 0 or index >= len(ids):
            return ""
        return ids[index]

    def _fill_combo(self, combo, ids, items, preferred):
        current = self._selected(combo, ids)
        choice = current or preferred
        new_ids = [item[0] for item in items]
        if new_ids == ids and combo.get_active() >= 0:
            return ids
        combo.remove_all()
        for item_id, label in items:
            combo.append(item_id, label)
        if choice in new_ids:
            combo.set_active(new_ids.index(choice))
        elif new_ids:
            combo.set_active(0)
        return new_ids

    def _sync_mode(self):
        target = self._selected(self.target_combo, self._target_ids)
        source = self._selected(self.source_combo, self._source_ids)
        wifi = target.startswith("wifi:")
        if wifi:
            if not self.hotspot_box.get_visible():
                self.hotspot_box.set_no_show_all(False)
                self.hotspot_box.show_all()
                self._show_secret(self.pass_row, self.hotspot_security.get_active_id())
        else:
            self.hotspot_box.hide()
        same = bool(wifi and source and target.split(":", 1)[-1] == source)
        if same and not self._sharing:
            self.warn_label.set_text(
                "A hotspot on this Wi-Fi adapter disconnects it. "
                "Use an Ethernet adapter as the LAN to keep the current Wi-Fi connection."
            )
            self.warn_label.show()
        else:
            self.warn_label.hide()

    def _refresh(self):
        if self._busy or self._refreshing:
            return True
        self._refreshing = True

        def work():
            try:
                snap = self.backend.snapshot()
                error = ""
            except ShareError as exc:
                snap = None
                error = str(exc)
            self.GLib.idle_add(self._apply, snap, error)

        threading.Thread(target=work, daemon=True).start()
        return True

    def _apply(self, snap, error):
        self._refreshing = False
        if error:
            self._show_error(error)
            return False
        if not snap:
            return False
        devices = snap["devices"]
        sources = [
            d
            for d in devices
            if d["connected"]
            and d["type"] in {"wifi", "ethernet"}
            and d.get("ipv4_method") != "shared"
            and d.get("ipv6_method") != "shared"
        ]
        source_items = [(LOCAL_WAN, "No internet, local network only")]
        source_items += [(d["iface"], source_label(d)) for d in sources]
        preferred_source = self.settings.get("source") or snap.get("default_iface") or ""
        self._source_ids = self._fill_combo(
            self.source_combo, self._source_ids, source_items, preferred_source
        )
        default = snap.get("default_iface")
        default_name = next((label for iface, label in source_items if iface == default), default)
        chosen_source = self._selected(self.source_combo, self._source_ids)
        if chosen_source == LOCAL_WAN:
            self.source_hint.set_text(
                "No WAN. The LAN is a private network. Devices can reach this computer and each other."
            )
        elif default_name:
            self.source_hint.set_text(f"WAN is {default_name}. Traffic from the LAN leaves through it.")
        targets = []
        for device in devices:
            if device.get("phone"):
                continue
            if device["type"] == "ethernet":
                targets.append((f"ethernet:{device['iface']}", target_label(device)))
            elif device["type"] == "wifi":
                targets.append((f"wifi:{device['iface']}", target_label(device)))
        sharing = snap.get("sharing")
        preferred_target = self.settings.get("target") or ""
        if sharing:
            kind = "wifi" if sharing["type"] == "wifi" else "ethernet"
            preferred_target = f"{kind}:{sharing['iface']}"
        elif not preferred_target:
            wifi_targets = [item[0] for item in targets if item[0].startswith("wifi:")]
            ethernet_targets = [item[0] for item in targets if item[0].startswith("ethernet:")]
            preferred_target = wifi_targets[0] if wifi_targets else (ethernet_targets[0] if ethernet_targets else "")
        self._target_ids = self._fill_combo(
            self.target_combo, self._target_ids, targets, preferred_target
        )
        self._sharing = bool(sharing)
        self._set_locked(bool(sharing))
        if sharing:
            self._show_sharing(sharing, snap["clients"])
            if not self._helpers_pending:
                self._maybe_dhcp6(sharing, snap.get("default_iface") or "")
        else:
            self._show_idle()
        self._sync_mode()
        self._update_network()
        return False

    def _maybe_dhcp6(self, sharing, upstream):
        if self._dhcp6_attempted or not sharing.get("ipv6") or sharing.get("dhcp6_running"):
            return
        self._dhcp6_attempted = True
        iface = sharing["iface"]

        def kick():
            try:
                ensure_dhcp6(iface, upstream)
            except ShareError as exc:
                _write_dhcp6_error(str(exc))
            self.GLib.idle_add(self._refresh)

        threading.Thread(target=kick, daemon=True).start()

    def _set_locked(self, locked):
        hold = locked or self._busy
        for widget in (
            self.source_combo,
            self.target_combo,
            self.ssid_entry,
            self.pass_entry,
            self.hotspot_security,
            self.hotspot_band,
            self.hotspot_channel,
            self.ipv4_check,
            self.ipv6_check,
            self.address_entry,
        ):
            widget.set_sensitive(not hold)
        self._finish_channel(self.hotspot_channel, self.hotspot_band, hold)
        if self._quitting or self._mode == "stop":
            self.button.set_sensitive(False)
        else:
            self.button.set_sensitive((not self._busy) or self._sharing)
        self._sync_tray()
        style = self.button.get_style_context()
        if locked:
            self.button.set_label("Stop sharing")
            style.remove_class("suggested-action")
            style.add_class("destructive-action")
        else:
            self.button.set_label("Start sharing")
            style.remove_class("destructive-action")
            style.add_class("suggested-action")

    def _show_idle(self):
        if not self._busy:
            self.header.set_subtitle("Not sharing")
        self.status_title.set_markup("<b>Not sharing</b>")
        self.status_body.set_text(
            "Choose the WAN first: the connection this computer already has, or no internet. "
            "Then choose the LAN: the Ethernet adapter or Wi-Fi adapter your devices will use."
        )
        self.page_link.hide()
        self.store.clear()
        self.empty_clients.show()
        self.tree.hide()

    def _show_sharing(self, sharing, clients):
        if sharing["type"] == "wifi":
            where = sharing["ssid"] or "Wi-Fi hotspot"
            if not self._busy:
                self.header.set_subtitle(f"Hotspot {where}")
        else:
            where = "Ethernet"
            if not self._busy:
                self.header.set_subtitle("Sharing over Ethernet")
        self.status_title.set_markup(f"<b>Sharing over {where}</b>")
        lines = []
        if sharing.get("wan_text"):
            lines.append(sharing["wan_text"])
        if sharing.get("address"):
            lines.append(f"Gateway   {sharing['address']}")
        if sharing.get("dhcp"):
            lines.append(f"DHCP      {sharing['dhcp']}")
        if sharing.get("dns"):
            lines.append(f"DNS       {sharing['dns']}")
        if sharing.get("ipv6") and sharing.get("ipv6_prefix"):
            lines.append(f"IPv6      {sharing['ipv6_prefix']}")
        elif sharing.get("ipv6"):
            lines.append("IPv6      waiting for a prefix from upstream")
        if sharing.get("ipv6"):
            if sharing.get("dhcp6"):
                lines.append(f"DHCPv6    {sharing['dhcp6']}")
            elif sharing.get("dhcp6_error"):
                lines.append(f"DHCPv6    {sharing['dhcp6_error']}")
            elif sharing.get("dhcp6_running"):
                lines.append("DHCPv6    waiting for a prefix from upstream")
            else:
                lines.append("DHCPv6    starting")
            if sharing.get("dhcp6_prefixes"):
                lines.append(f"Prefixes  {sharing['dhcp6_prefixes']}")
        if sharing.get("ssid"):
            lines.append(f"Network   {sharing['ssid']}")
        if sharing.get("security_label"):
            lines.append(f"Security  {sharing['security_label']}")
        if sharing.get("frequency_label"):
            lines.append(f"Frequency {sharing['frequency_label']}")
        if sharing.get("traffic"):
            lines.append(sharing["traffic"])
        if sharing.get("wan_data"):
            lines.append(sharing["wan_data"])
        if sharing.get("router_text"):
            lines.append(sharing["router_text"])
        elif sharing.get("router_error"):
            lines.append(f"Router    {sharing['router_error']}")
        self._lan_address = (sharing.get("address") or "").split("/", 1)[0]
        self.status_body.set_text("\n".join(lines) if lines else sharing["iface"])
        page_url = sharing.get("page_url") or ""
        if page_url:
            self.page_link.set_uri(page_url)
            self.page_link.set_label(f"Open status page ({page_url})")
            self.page_link.show()
        else:
            self.page_link.hide()
        self.store.clear()
        if clients:
            self.empty_clients.hide()
            self.tree.show()
            for client in clients:
                addresses = "\n".join(part for part in (client["ipv4"], client["ipv6"]) if part)
                self.store.append([client["vendor"], addresses, client["mac"], client.get("ipv4") or ""])
        else:
            self.tree.hide()
            self.empty_clients.set_text("Waiting for a device to connect.")
            self.empty_clients.show()

    def _tell(self, message):
        self._present()
        dialog = self.Gtk.MessageDialog(
            parent=self.window,
            flags=self.Gtk.DialogFlags.MODAL,
            type=self.Gtk.MessageType.INFO,
            buttons=self.Gtk.ButtonsType.OK,
            text=message,
        )
        dialog.run()
        dialog.destroy()

    def _show_note(self, message):
        self.info.set_message_type(self.Gtk.MessageType.INFO)
        self.info_label.set_text(message)
        self.info.show_all()

    def _show_error(self, message):
        self._present()
        self.info.set_message_type(self.Gtk.MessageType.ERROR)
        self.info_label.set_text(message)
        self.info.show_all()

    def _collect_settings(self):
        settings = {
            "source": self._selected(self.source_combo, self._source_ids),
            "target": self._selected(self.target_combo, self._target_ids),
            "ipv4": self.ipv4_check.get_active(),
            "ipv6": self.ipv6_check.get_active(),
            "address": self._chosen_address(),
            "dhcp_pool": self.pool_choice.get_active_id() or "standard",
            "dhcp_start": self.dhcp_start.get_text().strip(),
            "dhcp_end": self.dhcp_end.get_text().strip(),
            "dns": self.dns_choice.get_active_id() or "auto",
            "dns_custom": self.dns_entry.get_text().strip(),
            "ssid": self.ssid_entry.get_text().strip() or "Connectite",
            "password": self.pass_entry.get_text(),
            "security": self.hotspot_security.get_active_id() or "wpa2",
            "band": self.hotspot_band.get_active_id() or "auto",
            "channel": self.hotspot_channel.get_active_id() or "0",
            "ipv6_prefix": self.ipv6_choice.get_active_id() or "auto",
            "ipv6_address": self.ipv6_entry.get_text().strip(),
            "ipv6_pool": self.ipv6_pool.get_active_id() or "standard",
            "ipv6_start": self.ipv6_start.get_text().strip(),
            "ipv6_end": self.ipv6_end.get_text().strip(),
            "autostart": self.autostart.get_active(),
            "stay_awake": self.stay_awake.get_active(),
            "reservations": list(self.settings.get("reservations") or []),
        }
        return settings

    def _refresh_pins(self):
        rows = self.settings.get("reservations") or []
        if not rows:
            self.pin_list.set_text("No pinned addresses yet.")
            return
        lines = []
        for row in rows:
            name = f"{row.get('name')}.lan" if row.get("name") else "no name"
            lines.append(f"{name}   {row.get('ip', '')}   {row.get('mac', '')}")
        self.pin_list.set_text("\n".join(lines))

    def _on_client_selected(self, selection):
        model, iterator = selection.get_selected()
        if iterator is None:
            return
        vendor, _addresses, mac, ipv4 = model[iterator]
        slug = "".join(ch for ch in (vendor or "").lower() if ch.isalnum())[:12]
        if slug and slug != "connectite":
            self.pin_name.set_text(slug)
        if ipv4:
            self.pin_ip.set_text(ipv4.split("/", 1)[0])
        if mac:
            self.pin_mac.set_text(mac)

    def _on_pin(self, *_args):
        row = {
            "mac": self.pin_mac.get_text().strip(),
            "ip": self.pin_ip.get_text().strip(),
            "name": self.pin_name.get_text().strip(),
        }
        try:
            if row["name"]:
                normalize_lan_name(row["name"])
            existing = list(self.settings.get("reservations") or [])
            cleaned = normalize_reservations([*existing, row], self._chosen_address())
        except ShareError as exc:
            self._show_error(str(exc))
            return
        self.settings["reservations"] = cleaned
        save_settings(self.settings)
        self._refresh_pins()
        self._show_note("Pinned. The router uses it the next time sharing starts.")

    def _on_unpin(self, *_args):
        mac = self.pin_mac.get_text().strip().lower().replace("-", ":")
        rows = [
            row
            for row in self.settings.get("reservations") or []
            if str(row.get("mac", "")).lower() != mac
        ]
        self.settings["reservations"] = rows
        save_settings(self.settings)
        self._refresh_pins()

    def _on_stay_awake(self, button):
        enabled = button.get_active()
        self.settings["stay_awake"] = enabled
        save_settings(self.settings)
        if not self._sharing:
            return
        lan = getattr(self, "_lan_address", "")

        def work():
            try:
                if enabled:
                    ensure_router(lan, stay_awake=True)
                else:
                    stop_router()
            except ShareError as exc:
                self.GLib.idle_add(self._show_error, str(exc))
            self.GLib.idle_add(self._refresh)

        threading.Thread(target=work, daemon=True).start()

    def _on_autostart(self, _button):
        enabled = self.autostart.get_active()
        self.settings["autostart"] = enabled
        save_settings(self.settings)
        set_autostart(enabled)

    def _present(self, *_args):
        self.window.show()
        self.window.deiconify()
        self.window.present()

    def _tray_visible(self):
        if self.tray is None:
            return False
        if hasattr(self.tray, "is_embedded"):
            try:
                return bool(self.tray.is_embedded())
            except Exception:
                return False
        return True

    def _on_close(self, window, _event):
        if (self._sharing or self._busy) and self._tray_visible():
            window.hide()
            return True
        self._quit()
        return True

    def _on_window_state(self, window, event):
        from gi.repository import Gdk, GLib

        if event.new_window_state & Gdk.WindowState.ICONIFIED:
            GLib.idle_add(self._hide_to_tray)
        return False

    def _hide_to_tray(self):
        self.window.hide()
        self.window.deiconify()
        return False

    def _add_tray(self):
        self.tray_menu = self._tray_menu()
        icon_name = "connectite" if self.Gtk.IconTheme.get_default().has_icon("connectite") else "network-workgroup"
        try:
            import gi

            gi.require_version("XApp", "1.0")
            from gi.repository import XApp

            icon = XApp.StatusIcon()
            icon.set_name("connectite")
            icon.set_icon_name(icon_name)
            icon.set_tooltip_text(LAUNCHER_NAME)
            icon.set_visible(True)
            icon.connect("button-press-event", self._on_xapp_button)
            icon.set_secondary_menu(self.tray_menu)
            self.tray = icon
        except Exception:
            icon = self.Gtk.StatusIcon()
            icon.set_tooltip_text(LAUNCHER_NAME)
            path = APP_DIR / "connectite.svg"
            if path.exists():
                icon.set_from_file(str(path))
            else:
                icon.set_from_icon_name(icon_name)
            icon.connect("activate", lambda *_args: self._present())
            icon.connect("popup-menu", self._on_gtk_tray_menu)
            self.tray = icon
        self._sync_tray()

    def _tray_menu(self):
        menu = self.Gtk.Menu()
        self.tray_start = self.Gtk.MenuItem.new_with_label("Start")
        self.tray_stop = self.Gtk.MenuItem.new_with_label("Stop")
        help_item = self.Gtk.MenuItem.new_with_label("Help")
        about_item = self.Gtk.MenuItem.new_with_label("About")
        self.tray_update = self.Gtk.MenuItem.new_with_label("Update")
        self.tray_quit = self.Gtk.MenuItem.new_with_label("Quit")
        self.tray_start.connect("activate", self._tray_start_share)
        self.tray_stop.connect("activate", self._tray_stop_share)
        help_item.connect("activate", self._tray_help)
        about_item.connect("activate", self._tray_about)
        self.tray_update.connect("activate", self._on_update)
        self.tray_quit.connect("activate", self._quit)
        for item in (
            self.tray_start,
            self.tray_stop,
            help_item,
            about_item,
            self.tray_update,
            self.tray_quit,
        ):
            menu.append(item)
        menu.show_all()
        return menu

    def _sync_tray(self):
        if self.update_button is not None:
            self.update_button.set_sensitive(not self._busy and not self._quitting)
        if self.tray is None or self.tray_start is None:
            return
        if self._quitting:
            self.tray_start.set_sensitive(False)
            self.tray_stop.set_sensitive(False)
        else:
            self.tray_start.set_sensitive(not self._sharing and not self._busy)
            self.tray_stop.set_sensitive(self._sharing and self._mode != "stop")
        if self.tray_update is not None:
            self.tray_update.set_sensitive(not self._busy and not self._quitting)
        if self.tray_quit is not None:
            # Quit always tears the share down and closes Connectite.
            self.tray_quit.set_sensitive(True)
        if self._sharing:
            text = "Connectite — Sharing"
        else:
            text = "Connectite — Not sharing"
        self.tray.set_tooltip_text(text)

    def _on_xapp_button(self, _icon, _x, _y, button, _time, _position):
        if button == 1:
            self._present()

    def _on_gtk_tray_menu(self, icon, button, time):
        self.tray_menu.popup(None, None, icon.position_menu, icon, button, time)

    def _tray_start_share(self, *_args):
        if self._quitting or self._busy or self._sharing:
            return
        self._on_button(None)

    def _tray_stop_share(self, *_args):
        if self._quitting or self._mode == "stop" or not self._sharing:
            return
        self._on_button(None)

    def _tray_help(self, *_args):
        self._present()
        self._on_help()

    def _tray_about(self, *_args):
        self._present()
        self._on_about()

    def _on_update(self, *_args):
        if self._busy or self._quitting:
            return
        mode = install_mode()
        if mode == "source":
            self._tell(
                "This window is running from the source folder. Update works from the installed Connectite."
            )
            return
        self._busy = True
        self.button.set_sensitive(False)
        self._sync_tray()
        self.header.set_subtitle("Checking…")

        def work():
            error = ""
            version = ""
            url = ""
            try:
                version, url = fetch_latest_release()
            except UpdateError as exc:
                error = str(exc)
            except Exception as exc:
                error = str(exc)
            self.GLib.idle_add(self._update_checked, error, version, url, mode)

        threading.Thread(target=work, daemon=True).start()

    def _update_checked(self, error, version, url, mode):
        if self._quitting:
            return False
        if error:
            self._update_idle_done()
            self._show_error(error)
            return False
        if not version_is_newer(version, APP_VERSION):
            self._update_idle_done()
            self._tell(f"Connectite {APP_VERSION} is already the latest.")
            return False
        if not self._confirm(
            f"Update to Connectite {version}?",
            "This downloads the latest release from GitHub. "
            "A share that is already running stays up. Connectite will close and open again.",
            "Update",
        ):
            self._update_idle_done()
            return False
        self.header.set_subtitle("Updating…")

        def work():
            error = ""
            try:
                install_release(url, mode)
            except UpdateError as exc:
                error = str(exc)
            except Exception as exc:
                error = str(exc)
            self.GLib.idle_add(self._update_installed, error)

        threading.Thread(target=work, daemon=True).start()
        return False

    def _update_installed(self, error):
        if self._quitting:
            return False
        if error:
            self._update_idle_done()
            self._show_error(error)
            return False
        relaunch()
        return False

    def _update_idle_done(self):
        self._busy = False
        self.button.set_sensitive(True)
        self._sync_tray()
        self._refresh()

    def _quit(self, *_args):
        if self._quitting:
            return
        self._quitting = True
        self._job += 1
        self.button.set_sensitive(False)
        if getattr(self, "quit_button", None) is not None:
            self.quit_button.set_sensitive(False)
        self._sync_tray()
        self.header.set_subtitle("Stopping…")
        if hasattr(self, "GLib"):
            self.GLib.timeout_add_seconds(8, self._force_quit_timeout)

        def work():
            error = ""
            try:
                self.backend.stop()
            except ShareError as exc:
                error = str(exc)
            except Exception as exc:
                error = str(exc)
            if hasattr(self, "GLib"):
                self.GLib.idle_add(self._quit_finished, error)
            else:
                self._quit_finished(error)

        threading.Thread(target=work, daemon=True).start()

    def _force_quit_timeout(self):
        if self._quitting:
            self._quit_finished("Timed out waiting for stop; closing.")
        return False

    def _quit_finished(self, error):
        if error:
            print(error, file=sys.stderr)
        app = self.window.get_application()
        if app is not None:
            if getattr(app, "_held", False):
                app._held = False
                try:
                    app.release()
                except Exception:
                    pass
            app.quit()
        try:
            self.window.destroy()
        except Exception:
            pass
        return False

    def _share_is_up(self, job):
        if self._quitting or job != self._job or self._mode == "stop":
            return False
        self._sharing = True
        self._busy = False
        self._mode = ""
        self._set_locked(True)
        self._refresh()
        return False

    def _on_button(self, _button):
        if self._quitting or self._mode == "stop":
            return
        if self._sharing:
            self._run("Stopping…", self.backend.stop, "stop")
            return
        if self._busy:
            return
        target = self._selected(self.target_combo, self._target_ids)
        source = self._selected(self.source_combo, self._source_ids)
        if target.startswith("wifi:") and target.split(":", 1)[1] == source:
            if not self._confirm(
                "Start the hotspot?",
                "This Wi-Fi adapter will disconnect from its current network. "
                "The hotspot can share internet only when another adapter, such as Ethernet, is online.",
                "Start hotspot",
            ):
                return
        settings = self._collect_settings()
        save_settings(settings)
        self.settings = settings
        mode, _, iface = target.partition(":")

        def work(job):
            notify = lambda: self.GLib.idle_add(self._share_is_up, job)
            if mode == "wifi":
                self.backend.start_hotspot(
                    iface,
                    source,
                    settings["ssid"],
                    settings["password"],
                    settings["ipv4"],
                    settings["ipv6"],
                    settings["address"],
                    allow_same_radio=True,
                    security=settings["security"],
                    band=settings["band"],
                    channel=settings["channel"],
                    dhcp_pool=settings["dhcp_pool"],
                    dhcp_start=settings["dhcp_start"],
                    dhcp_end=settings["dhcp_end"],
                    dns_mode=settings["dns"],
                    dns_custom=settings["dns_custom"],
                    ipv6_mode=settings["ipv6_prefix"],
                    ipv6_custom=settings["ipv6_address"],
                    ipv6_pool=settings["ipv6_pool"],
                    ipv6_start=settings["ipv6_start"],
                    ipv6_end=settings["ipv6_end"],
                    reservations=settings["reservations"],
                    stay_awake=settings["stay_awake"],
                    on_up=notify,
                )
            else:
                self.backend.start_wired(
                    iface,
                    source,
                    settings["ipv4"],
                    settings["ipv6"],
                    settings["address"],
                    dhcp_pool=settings["dhcp_pool"],
                    dhcp_start=settings["dhcp_start"],
                    dhcp_end=settings["dhcp_end"],
                    dns_mode=settings["dns"],
                    dns_custom=settings["dns_custom"],
                    ipv6_mode=settings["ipv6_prefix"],
                    ipv6_custom=settings["ipv6_address"],
                    ipv6_pool=settings["ipv6_pool"],
                    ipv6_start=settings["ipv6_start"],
                    ipv6_end=settings["ipv6_end"],
                    reservations=settings["reservations"],
                    stay_awake=settings["stay_awake"],
                    on_up=notify,
                )

        self._run("Starting…", work, "start")

    def _confirm(self, title, text, ok_label):
        self._present()
        dialog = self.Gtk.MessageDialog(
            parent=self.window,
            flags=self.Gtk.DialogFlags.MODAL,
            type=self.Gtk.MessageType.WARNING,
            buttons=self.Gtk.ButtonsType.CANCEL,
            text=title,
        )
        dialog.format_secondary_text(text)
        dialog.add_button(ok_label, self.Gtk.ResponseType.OK)
        response = dialog.run()
        dialog.destroy()
        return response == self.Gtk.ResponseType.OK

    def _run(self, message, func, mode):
        self._job += 1
        job = self._job
        self._busy = True
        self._mode = mode
        if mode == "start":
            self._helpers_pending = True
            self._helper_job = job
        self.button.set_sensitive(False)
        self._sync_tray()
        self.header.set_subtitle(message)
        self.info.hide()

        def work():
            error = ""
            try:
                func(job) if mode == "start" else func()
            except ShareError as exc:
                error = str(exc)
            except Exception as exc:  # surface unexpected failures in the window
                error = str(exc)
            self.GLib.idle_add(self._finished, error, job)

        threading.Thread(target=work, daemon=True).start()

    def _finished(self, error, job):
        if job == self._helper_job:
            self._helpers_pending = False
        if self._quitting or job != self._job:
            return False
        self._busy = False
        self._mode = ""
        self.button.set_sensitive(True)
        if error:
            self._show_error(error)
        self._refresh()
        return False


def _update_self_test():
    assert source_label(
        {"type": "ethernet", "iface": "usb0", "ipv4": "192.168.42.20", "phone": True, "phone_name": "Pixel 8"}
    ) == "Android phone · Pixel 8 · 192.168.42.20"
    assert source_label(
        {"type": "ethernet", "iface": "usb0", "ipv4": "", "phone": True, "phone_name": ""}
    ) == "Android phone"
    assert source_label({"type": "ethernet", "iface": "enp0s1", "ipv4": "", "phone": False}) == "Ethernet · enp0s1"
    assert source_label(
        {
            "type": "wifi",
            "iface": "wlan0",
            "ssid": "Home Wi-Fi",
            "freq": "5 GHz",
            "ipv4": "",
            "chipset": "Intel Dual Band Wireless-AC 7265",
        }
    ) == "Wi-Fi · Intel Dual Band Wireless-AC 7265 · Home Wi-Fi · 5 GHz"
    assert target_label(
        {"type": "ethernet", "iface": "enx1", "chipset": "Realtek RTL8111/8168/8411"}
    ) == "Ethernet (enx1) · Realtek RTL8111/8168/8411"
    wide, tall = portrait_window_size(1920, 1038)
    assert tall > wide and wide < 1920 and tall < 1038
    narrow, high = portrait_window_size(800, 1280)
    assert high > narrow and narrow < 800 and high < 1280
    assert parse_version("v1.3.6") == (1, 3, 6)
    assert parse_version("1.3") == (1, 3)
    assert parse_version("1.3.6-extra") == ()
    assert version_is_newer("1.3.6", "1.3.5")
    assert version_is_newer("1.3.10", "1.3.6")
    assert version_is_newer("1.4.0", "1.3.9")
    assert not version_is_newer("1.3.6", "1.3.6")
    assert not version_is_newer("1.3.5", "1.3.6")
    assert not version_is_newer("nope", "1.3.6")
    official = "https://github.com/owenjbrady/connectite/releases/download/v1.3.6/connectite_1.3.6_all.deb"
    assert release_url_allowed(RELEASE_API)
    assert release_url_allowed(official)
    assert release_url_allowed("https://objects.githubusercontent.com/connectite/pkg")
    assert not release_url_allowed("http://github.com/owenjbrady/connectite/releases/download/v1.3.6/connectite_1.3.6_all.deb")
    assert not release_url_allowed("https://github.com/other/connectite/releases/download/v1.3.6/connectite_1.3.6_all.deb")
    assert not release_url_allowed("https://example.com/connectite_1.3.6_all.deb")
    assert not release_url_allowed("https://user:pass@github.com/owenjbrady/connectite/releases/download/v1.3.6/connectite_1.3.6_all.deb")
    version, url = release_deb(
        {
            "tag_name": "v9.9.9",
            "assets": [
                {"name": "notes.txt", "browser_download_url": "https://example.com/notes.txt"},
                {"name": "connectite_9.9.9_all.deb", "browser_download_url": official.replace("1.3.6", "9.9.9")},
            ],
        }
    )
    assert version == "9.9.9"
    assert url.endswith("/connectite_9.9.9_all.deb")
    assert release_deb({"tag_name": "v1", "assets": []}) == ("1", "")
    assert install_mode("/usr/share/connectite") == "system"
    assert install_mode(Path.home() / ".local" / "share" / "connectite") == "user"
    assert install_mode(APP_DIR) == "source"
    command = system_install_command("/tmp/connectite_1.3.6_all.deb")
    assert command[0].endswith("pkexec")
    assert command[1].endswith("apt-get")
    assert command[2:] == ["install", "-y", "/tmp/connectite_1.3.6_all.deb"]
    assert "shell" not in command

    work = Path(tempfile.mkdtemp(prefix="connectite-update-test-"))
    try:
        stage = work / "stage"
        debian = stage / "DEBIAN"
        debian.mkdir(parents=True)
        os.chmod(stage, 0o755)
        os.chmod(debian, 0o755)
        (debian / "control").write_text(
            "Package: connectite\nVersion: 9.9.9\nArchitecture: all\nMaintainer: test\nDescription: test\n"
        )
        bundled = stage / "usr" / "share" / "connectite"
        bundled.mkdir(parents=True)
        for name in USER_RELEASE_FILES:
            (bundled / name).write_text(f"payload {name}\n")
        (bundled / "future_module.py").write_text("payload future_module.py\n")
        policy_dir = stage / "usr" / "share" / "polkit-1" / "actions"
        policy_dir.mkdir(parents=True)
        (policy_dir / "com.owenbrady.connectite.policy").write_text("policy\n")
        doc = stage / "usr" / "share" / "doc" / "connectite"
        doc.mkdir(parents=True)
        (doc / "README.md").write_text("readme\n")
        deb = work / "connectite_9.9.9_all.deb"
        built = subprocess.run(
            ["dpkg-deb", "--build", str(stage), str(deb)],
            check=False,
            capture_output=True,
            text=True,
        )
        assert built.returncode == 0, built.stderr
        extracted = work / "extracted"
        extract_deb(deb, extracted)
        prefix = work / "home" / ".local"
        home = work / "home"
        (home / "Desktop").mkdir(parents=True)
        apply_user_files(extracted, prefix, home=home)
        installed = prefix / "share" / "connectite"
        assert (installed / "connectite.py").read_text() == "payload connectite.py\n"
        assert (installed / "future_module.py").read_text() == "payload future_module.py\n"
        assert (installed / "com.owenbrady.connectite.policy").read_text() == "policy\n"
        wrapper = (prefix / "bin" / "connectite").read_text()
        assert wrapper.startswith("#!/bin/sh\n")
        assert str(prefix / "share" / "connectite" / "connectite.py") in wrapper
        desktop = (prefix / "share" / "applications" / "connectite.desktop").read_text()
        assert "Version=1.0" in desktop
        assert f"Exec={prefix / 'bin' / 'connectite'}" in desktop
        assert (home / "Desktop" / "Connectite.desktop").read_text() == desktop
        linked = extracted / "usr" / "share" / "connectite" / "help.txt"
        linked.unlink()
        linked.symlink_to("/etc/passwd")
        try:
            apply_user_files(extracted, prefix, home=home)
        except UpdateError:
            pass
        else:
            raise AssertionError("symlink was copied")
        assert (prefix / "share" / "connectite" / "help.txt").read_text() == "payload help.txt\n"
    finally:
        shutil.rmtree(work)


def main():
    if "--test" in sys.argv:
        import backend

        backend._self_test()
        _update_self_test()
        print("update ok")
        return 0
    if "--start" in sys.argv:
        try:
            apply_saved()
        except ShareError as exc:
            log = SETTINGS_PATH.parent / "last-error.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text(str(exc) + "\n")
            print(exc, file=sys.stderr)
            return 1
        return 0
    if "--status" in sys.argv:
        snap = Backend().snapshot()
        sharing = snap.get("sharing")
        if not sharing:
            print("Not sharing")
            print(f"Default route: {snap.get('default_iface') or 'none'}")
            return 0
        print(f"Sharing on {sharing['iface']} via {sharing['connection']}")
        if sharing.get("ssid"):
            detail = "  ".join(
                part
                for part in (sharing.get("security_label"), sharing.get("frequency_label"))
                if part
            )
            print(f"Network {sharing['ssid']}  {detail}".rstrip())
        print(f"IPv4 {sharing['address']}  DHCP {sharing['dhcp']}")
        if sharing.get("dns"):
            print(f"DNS {sharing['dns']}")
        print(f"IPv6 {sharing['ipv6_prefix'] or 'waiting'}")
        if sharing.get("ipv6"):
            if sharing.get("dhcp6"):
                print(f"DHCPv6 {sharing['dhcp6']}")
            elif sharing.get("dhcp6_error"):
                print(f"DHCPv6 {sharing['dhcp6_error']}")
            else:
                print("DHCPv6 not running")
            if sharing.get("dhcp6_prefixes"):
                print(f"Prefixes {sharing['dhcp6_prefixes']}")
        for client in snap["clients"]:
            print(f"  {client['vendor']}  {client['ipv4']}  {client['ipv6']}  {client['mac']}")
        return 0

    import gi

    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk

    class Application(Gtk.Application):
        def __init__(self):
            super().__init__(application_id="com.owenbrady.connectite")
            self.window = None

        def do_activate(self):
            if self.window is None:
                try:
                    self.window = ShareWindow(self).window
                except Exception:
                    import traceback

                    trace = traceback.format_exc()
                    try:
                        log = SETTINGS_PATH.parent / "last-error.log"
                        log.parent.mkdir(parents=True, exist_ok=True)
                        log.write_text(trace)
                    except OSError:
                        pass
                    print(trace, file=sys.stderr)
                    self.quit()
                    return
                self.hold()
                self._held = True
            else:
                self.window.show()
                self.window.deiconify()
                self.window.present()

    app = Application()
    return app.run([sys.argv[0]])


if __name__ == "__main__":
    raise SystemExit(main())

