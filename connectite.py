#!/usr/bin/env python3
"""Connectite for Linux — Internet Sharing Tool. By Owen Brady."""

from __future__ import annotations

import sys
import threading
from pathlib import Path

from backend import (
    ADDRESS_PRESETS,
    BAND_24,
    BAND_5,
    DNS_OPTIONS,
    POOL_OPTIONS,
    SETTINGS_PATH,
    Backend,
    ShareError,
    _write_dhcp6_error,
    apply_saved,
    ensure_dhcp6,
    load_settings,
    network_preview,
    save_settings,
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
APP_DESCRIPTION = "Internet Sharing Tool for Debian Linux"
LAUNCHER_NAME = "Connectite"
APP_AUTHOR = "Owen Brady"
APP_VERSION = "1.0"
APP_DIR = Path(__file__).resolve().parent
DESKTOP_NAME = "connectite.desktop"
AUTOSTART_DIR = Path.home() / ".config" / "autostart"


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


def target_label(device):
    if device["type"] == "wifi":
        return f"Wi-Fi hotspot ({device['iface']})"
    kind = "USB Ethernet" if device["iface"].startswith("enx") else "Ethernet"
    return f"{kind} ({device['iface']})"


def source_label(device):
    if device["type"] == "wifi":
        name = device["ssid"] or device["connection"] or device["iface"]
        base = f"Wi-Fi · {name}"
        if device.get("freq"):
            base = f"{base} · {device['freq']}"
    else:
        kind = "USB Ethernet" if device["iface"].startswith("enx") else "Ethernet"
        base = f"{kind} · {device['iface']}"
    if device["ipv4"]:
        return f"{base} · {device['ipv4']}"
    return base


class ShareWindow:
    def __init__(self, app):
        import gi

        gi.require_version("Gtk", "3.0")
        from gi.repository import Gtk

        self.Gtk = Gtk
        self.backend = Backend()
        self.settings = load_settings()
        self._busy = False
        self._refreshing = False
        self._sharing = False
        self._dhcp6_attempted = False
        self._source_ids = []
        self._target_ids = []
        self._device_types = {}
        self._wifi_ifaces = []

        self.window = Gtk.ApplicationWindow(application=app, title=APP_NAME)
        self.window.set_default_size(520, 640)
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
        self.help_button = Gtk.Button(label="Help")
        self.help_button.set_tooltip_text("How to share a connection and join Wi-Fi")
        self.help_button.connect("clicked", self._on_help)
        header.pack_end(self.help_button)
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
        root.pack_start(self._section("Internet to share", self.source_combo), False, False, 0)
        self.source_hint = self._hint("Sharing follows this connection.")
        root.pack_start(self.source_hint, False, False, 0)
        root.pack_start(self._join_section(), False, False, 0)

        self.target_combo = Gtk.ComboBoxText()
        self.target_combo.connect("changed", lambda *_: self._sync_mode())
        root.pack_start(self._section("Share over", self.target_combo), False, False, 0)

        self.hotspot_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.ssid_entry = Gtk.Entry()
        self.ssid_entry.set_text(self.settings.get("ssid") or "Connectite")
        self.ssid_entry.set_placeholder_text("Network name")
        self.hotspot_box.pack_start(self._section("Hotspot name", self.ssid_entry), False, False, 0)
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
        root.pack_start(self.hotspot_box, False, False, 0)

        self.warn_label = self._hint("")
        self.warn_label.get_style_context().add_class("warning")
        root.pack_start(self.warn_label, False, False, 0)

        options = Gtk.Box(spacing=16)
        self.ipv4_check = Gtk.CheckButton.new_with_label("IPv4 and DHCP")
        self.ipv4_check.set_active(bool(self.settings.get("ipv4", True)))
        self.ipv4_check.set_tooltip_text("Give devices an address and share the internet connection.")
        self.ipv6_check = Gtk.CheckButton.new_with_label("IPv6 and DHCP")
        self.ipv6_check.set_active(bool(self.settings.get("ipv6", True)))
        self.ipv6_check.set_tooltip_text(
            "Announce an IPv6 prefix, give devices an address with DHCP, "
            "and give a router a prefix for its own network."
        )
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
        network_box.pack_start(self._section("IP range", self.address_choice), False, False, 0)
        network_box.pack_start(self.address_row, False, False, 0)
        network_box.pack_start(self._section("DHCP pool", self.pool_choice), False, False, 0)
        network_box.pack_start(self.pool_custom_row, False, False, 0)
        network_box.pack_start(self._section("DNS", self.dns_choice), False, False, 0)
        network_box.pack_start(self.dns_row, False, False, 0)
        network_box.pack_start(self.network_hint, False, False, 0)
        network_box.pack_start(
            self._hint("Used the next time sharing starts. A share that is already running keeps its current range and DNS."),
            False,
            False,
            0,
        )
        expander.add(network_box)
        root.pack_start(expander, False, False, 0)

        self.button = Gtk.Button(label="Start sharing")
        self.button.get_style_context().add_class("suggested-action")
        self.button.get_style_context().add_class("share-button")
        self.button.connect("clicked", self._on_button)
        root.pack_start(self.button, False, False, 0)

        self.autostart = Gtk.CheckButton.new_with_label("Start sharing when I log in")
        self.autostart.set_active(bool(self.settings.get("autostart")))
        self.autostart.connect("toggled", self._on_autostart)
        root.pack_start(self.autostart, False, False, 0)

        self.status_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.status_panel.get_style_context().add_class("status-panel")
        self.status_title = Gtk.Label(xalign=0)
        self.status_title.set_markup("<b>Not sharing</b>")
        self.status_body = Gtk.Label(xalign=0)
        self.status_body.set_line_wrap(True)
        self.status_body.set_selectable(True)
        self.status_panel.pack_start(self.status_title, False, False, 0)
        self.status_panel.pack_start(self.status_body, False, False, 0)
        root.pack_start(self.status_panel, False, False, 0)

        root.pack_start(self._title("Connected devices"), False, False, 0)
        self.store = Gtk.ListStore(str, str, str)
        tree = Gtk.TreeView(model=self.store)
        tree.set_headers_visible(True)
        for index, title in enumerate(("Device", "Address", "MAC")):
            column = Gtk.TreeViewColumn(title, Gtk.CellRendererText(), text=index)
            column.set_resizable(True)
            column.set_expand(index == 1)
            tree.append_column(column)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_min_content_height(96)
        scroll.set_propagate_natural_height(False)
        scroll.add(tree)
        self.tree = tree
        self.empty_clients = self._hint("No devices yet. Plug the router into its WAN port.")
        client_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        client_box.pack_start(scroll, True, True, 0)
        client_box.pack_start(self.empty_clients, False, False, 0)
        root.pack_start(client_box, True, True, 0)

        self.window.show_all()
        self.hotspot_box.hide()
        self.warn_label.hide()
        self._show_secret(self.pass_row, self.hotspot_security.get_active_id())
        self._show_secret(self.join_pass_row, self.join_security.get_active_id())
        self._update_network()
        self._refresh()
        from gi.repository import GLib

        self.GLib = GLib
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

    def _join_section(self):
        self.join_expander = self.Gtk.Expander(label="Connect to a Wi-Fi network")
        join_box = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=8)
        join_box.set_margin_top(8)
        join_box.pack_start(
            self._hint("Join a network on the Wi-Fi adapter. This leaves the network it is using now."),
            False,
            False,
            0,
        )
        self.join_ssid = self.Gtk.Entry()
        self.join_ssid.set_text(self.settings.get("join_ssid") or "")
        self.join_ssid.set_placeholder_text("Network name")
        join_box.pack_start(self._section("Network name", self.join_ssid), False, False, 0)
        self.join_security = self._choice_combo(
            SECURITY_OPTIONS, self.settings.get("join_security"), "wpa2"
        )
        self.join_security.connect("changed", self._on_join_security)
        join_box.pack_start(self._section("Encryption", self.join_security), False, False, 0)
        self.join_band = self._choice_combo(BAND_OPTIONS, self.settings.get("join_band"), "auto")
        self.join_band.connect("changed", self._on_join_band)
        join_box.pack_start(self._section("Frequency", self.join_band), False, False, 0)
        self.join_channel = self.Gtk.ComboBoxText()
        self._refill_channels(
            self.join_channel,
            self.join_band.get_active_id(),
            str(self.settings.get("join_channel") or "0"),
        )
        join_box.pack_start(self._section("Channel", self.join_channel), False, False, 0)
        self.join_pass = self.Gtk.Entry()
        self.join_pass.set_text(self.settings.get("join_password") or "")
        self.join_pass.set_visibility(True)
        self.join_pass.set_placeholder_text("Password, at least 8 characters")
        self.join_pass.set_icon_from_icon_name(
            self.Gtk.EntryIconPosition.SECONDARY, "view-conceal-symbolic"
        )
        self.join_pass.connect("icon-press", self._toggle_password)
        self.join_pass_row = self._section("Password", self.join_pass)
        join_box.pack_start(self.join_pass_row, False, False, 0)
        self.join_button = self.Gtk.Button(label="Connect")
        self.join_button.connect("clicked", self._on_join)
        join_box.pack_start(self.join_button, False, False, 0)
        self.join_expander.add(join_box)
        return self.join_expander

    def _chosen_address(self):
        choice = self.address_choice.get_active_id() or "custom"
        if choice == "custom":
            return self.address_entry.get_text().strip() or "10.42.0.1/24"
        return choice

    def _update_network(self, *_args):
        custom_address = (self.address_choice.get_active_id() or "") == "custom"
        custom_pool = (self.pool_choice.get_active_id() or "") == "custom"
        custom_dns = (self.dns_choice.get_active_id() or "") == "custom"
        if custom_address:
            self.address_row.show()
        else:
            self.address_row.hide()
        if custom_pool:
            self.pool_custom_row.show()
        else:
            self.pool_custom_row.hide()
        if custom_dns:
            self.dns_row.show()
        else:
            self.dns_row.hide()
        self.network_hint.set_text(
            network_preview(
                self._chosen_address(),
                self.pool_choice.get_active_id() or "standard",
                self.dhcp_start.get_text(),
                self.dhcp_end.get_text(),
                self.dns_choice.get_active_id() or "auto",
                self.dns_entry.get_text(),
            )
        )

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

    def _on_join_security(self, combo):
        self._show_secret(self.join_pass_row, combo.get_active_id())

    def _on_join_band(self, combo):
        self._refill_channels(self.join_channel, combo.get_active_id())

    def _finish_channel(self, channel, band, hold):
        channel.set_sensitive((not hold) and band.get_active_id() in {"bg", "a"})

    def _on_about(self, *_args):
        dialog = self.Gtk.AboutDialog(transient_for=self.window, modal=True)
        dialog.set_program_name(APP_NAME)
        dialog.set_version(APP_VERSION)
        dialog.set_comments(APP_DESCRIPTION)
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
                "Choose the internet connection and the adapter to share over, then start sharing."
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
            self.hotspot_box.show()
        else:
            self.hotspot_box.hide()
        same = bool(wifi and source and target.split(":", 1)[-1] == source)
        if same and not self._sharing:
            self.warn_label.set_text(
                "A hotspot on this Wi-Fi adapter disconnects it. "
                "Share over USB Ethernet to keep the current Wi-Fi connection."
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
        self._device_types = {device["iface"]: device["type"] for device in devices}
        self._wifi_ifaces = [device["iface"] for device in devices if device["type"] == "wifi"]
        sources = [
            d
            for d in devices
            if d["connected"]
            and d["type"] in {"wifi", "ethernet"}
            and d.get("ipv4_method") != "shared"
            and d.get("ipv6_method") != "shared"
        ]
        source_items = [(d["iface"], source_label(d)) for d in sources]
        preferred_source = self.settings.get("source") or snap.get("default_iface") or ""
        self._source_ids = self._fill_combo(
            self.source_combo, self._source_ids, source_items, preferred_source
        )
        default = snap.get("default_iface")
        default_name = next((label for iface, label in source_items if iface == default), default)
        if default_name:
            self.source_hint.set_text(f"Internet is coming from {default_name}.")
        targets = []
        for device in devices:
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
            ethernet_targets = [item[0] for item in targets if item[0].startswith("ethernet:")]
            preferred_target = ethernet_targets[0] if ethernet_targets else ""
        self._target_ids = self._fill_combo(
            self.target_combo, self._target_ids, targets, preferred_target
        )
        self._sharing = bool(sharing)
        self._set_locked(bool(sharing))
        if sharing:
            self._show_sharing(sharing, snap["clients"])
            self._maybe_dhcp6(sharing, snap.get("default_iface") or "")
        else:
            self._show_idle()
        self._sync_mode()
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
            self.join_ssid,
            self.join_pass,
            self.join_security,
            self.join_band,
            self.join_channel,
            self.join_button,
        ):
            widget.set_sensitive(not hold)
        self._finish_channel(self.hotspot_channel, self.hotspot_band, hold)
        self._finish_channel(self.join_channel, self.join_band, hold)
        self.button.set_sensitive(not self._busy)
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
        self.header.set_subtitle("Not sharing")
        self.status_title.set_markup("<b>Not sharing</b>")
        self.status_body.set_text(
            "Choose the adapter to share over, then start. "
            "On a router, use the WAN port so it can take an address."
        )
        self.store.clear()
        self.empty_clients.show()
        self.tree.hide()

    def _show_sharing(self, sharing, clients):
        if sharing["type"] == "wifi":
            where = sharing["ssid"] or "Wi-Fi hotspot"
            self.header.set_subtitle(f"Hotspot {where}")
        else:
            kind = "USB Ethernet" if sharing["iface"].startswith("enx") else "Ethernet"
            where = kind
            self.header.set_subtitle(f"Sharing over {kind}")
        self.status_title.set_markup(f"<b>Sharing over {where}</b>")
        lines = []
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
        self.status_body.set_text("\n".join(lines) if lines else sharing["iface"])
        self.store.clear()
        if clients:
            self.empty_clients.hide()
            self.tree.show()
            for client in clients:
                addresses = "\n".join(part for part in (client["ipv4"], client["ipv6"]) if part)
                self.store.append([client["vendor"], addresses, client["mac"]])
        else:
            self.tree.hide()
            self.empty_clients.set_text("Waiting for a device to connect.")
            self.empty_clients.show()

    def _show_error(self, message):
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
            "join_ssid": self.join_ssid.get_text().strip(),
            "join_password": self.join_pass.get_text(),
            "join_security": self.join_security.get_active_id() or "wpa2",
            "join_band": self.join_band.get_active_id() or "auto",
            "join_channel": self.join_channel.get_active_id() or "0",
            "autostart": self.autostart.get_active(),
        }
        return settings

    def _on_autostart(self, _button):
        enabled = self.autostart.get_active()
        self.settings["autostart"] = enabled
        save_settings(self.settings)
        set_autostart(enabled)

    def _on_button(self, _button):
        if self._sharing:
            self._run("Stopping…", self.backend.stop)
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

        def work():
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
                )

        self._run("Starting…", work)

    def _confirm(self, title, text, ok_label):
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

    def _join_iface(self):
        source = self._selected(self.source_combo, self._source_ids)
        if self._device_types.get(source) == "wifi":
            return source
        if self._wifi_ifaces:
            return self._wifi_ifaces[0]
        return ""

    def _on_join(self, _button):
        if self._sharing or self._busy:
            return
        ssid = self.join_ssid.get_text().strip()
        security = self.join_security.get_active_id() or "wpa2"
        band = self.join_band.get_active_id() or "auto"
        channel = self.join_channel.get_active_id() or "0"
        password = "" if security in {"open", "owe"} else self.join_pass.get_text()
        if not ssid:
            self._show_error("Enter a network name.")
            return
        iface = self._join_iface()
        if not iface:
            self._show_error("No Wi-Fi adapter is available.")
            return
        if not self._confirm(
            f"Connect to {ssid}?",
            "The computer will leave its current Wi-Fi network and use these encryption and frequency settings.",
            "Connect",
        ):
            return
        settings = self._collect_settings()
        save_settings(settings)
        self.settings = settings

        def work():
            self.backend.connect_wifi(iface, ssid, password, security, band, channel)

        self._run("Connecting…", work)

    def _run(self, message, func):
        self._busy = True
        self.button.set_sensitive(False)
        self.join_button.set_sensitive(False)
        self.header.set_subtitle(message)
        self.info.hide()

        def work():
            error = ""
            try:
                func()
            except ShareError as exc:
                error = str(exc)
            except Exception as exc:  # surface unexpected failures in the window
                error = str(exc)
            self.GLib.idle_add(self._finished, error)

        threading.Thread(target=work, daemon=True).start()

    def _finished(self, error):
        self._busy = False
        self.button.set_sensitive(True)
        if error:
            self._show_error(error)
        self._refresh()
        return False


def main():
    if "--test" in sys.argv:
        import backend

        backend._self_test()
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
                self.window = ShareWindow(self).window
            self.window.present()

    app = Application()
    return app.run([sys.argv[0]])


if __name__ == "__main__":
    raise SystemExit(main())
