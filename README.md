# Connectite for Linux

Connectite turns a Debian-based computer into a straightforward, dual-stack software router. Choose an upstream **WAN** interface and a downstream **LAN** interface, and Connectite handles addressing, local DNS, DHCPv4/DHCPv6, prefix delegation, and NAT so connected devices or even another hardware router can get online through this machine.

## Download

Download [connectite_1.3.14_all.deb](https://github.com/owenjbrady/connectite/releases/download/v1.3.14/connectite_1.3.14_all.deb) and install it with `apt`:

```bash
sudo apt install ./connectite_1.3.14_all.deb
```

`apt` pulls in all required system packages automatically. To uninstall later, run `sudo apt remove connectite`. You can also build the `.deb` from source or install directly via `./install.sh` (both covered below).

## How It Works

Every share pairs a **WAN** (upstream) with a **LAN** (downstream):

- **WAN (Upstream)**: The connection this computer already uses Wi-Fi, Ethernet, a USB-tethered Android phone, or **No internet** for an isolated local network. All downstream traffic routes out through the WAN.
  - **Android USB tethering**: Connect your phone over USB and enable USB tethering on the device (Connectite does not toggle tethering remotely). Connectite identifies it as `Android phone` including the phone model when exposed over USB while leaving Wi-Fi or a second Ethernet port free for the LAN. Phone tethering typically provides IPv4 only; a private IPv6 range on the LAN still operates normally.
- **LAN (Downstream)**: The network Connectite creates on any Ethernet adapter or a local Wi-Fi broadcast. This machine acts as the default gateway, serving DHCPv4/DHCPv6 leases, local `.lan` hostnames (such as `connectite.lan`), NTP time, and a live status page.
  - **Feeding another router**: Connect your LAN Ethernet adapter to the downstream router's WAN port. Keep the WAN and LAN on separate interfaces so the upstream connection remains undisturbed. When **Stay awake while routing** is enabled, Connectite inhibits sleep even when a laptop lid is closed.
  - **Local-only mode**: Selecting no internet still stands up a full private LAN so connected devices can reach this machine and one another without external routing.

## Screenshots

Sharing a Home Wi-Fi WAN out over Ethernet:

![The Connectite window while sharing over Ethernet. The WAN is Home Wi-Fi and the LAN is Ethernet.](docs/images/gui.png)

![Address ranges, DNS, and the sharing controls.](docs/images/gui-settings.png)

Sharing Ethernet WAN out as a WPA2 Personal Wi-Fi hotspot (broadcast controls appear automatically when a Wi-Fi adapter is selected as the LAN):

![Ethernet in, and a Wi-Fi broadcast out, with WPA2 Personal selected.](docs/images/gui-wifi.png)

While sharing is active, visit `http://connectite.lan:53902/` from any device on the LAN to view the gateway addresses, battery status, WAN route, and visible neighbours:

![The Connectite status page, with example addresses.](docs/images/status.png)

## Supported Systems & Dependencies

Connectite targets LMDE, Debian, Ubuntu, and derivatives that use **NetworkManager**, **GTK 3**, **dnsmasq**, and **systemd** (other distributions are not supported).

| Package | Purpose |
| --- | --- |
| `python3` | Runs Connectite |
| `python3-gi` | Python bindings for GTK |
| `gir1.2-gtk-3.0` | Application window and widgets |
| `gir1.2-gdkpixbuf-2.0` | Icon rendering in the About dialogue |
| `network-manager` | Interface management, NAT sharing, and Wi-Fi AP mode |
| `dnsmasq-base` | IPv4 DHCP and local DNS for shared adapters |
| `wpasupplicant` | WPA2, WPA3, and Enhanced Open authentication |
| `wireless-regdb` | Regulatory domain channel rules |
| `iw` | Wireless band and frequency inspection |
| `iproute2` | Routing tables, addresses, and neighbour discovery |
| `polkitd` or `policykit-1` | Authorizes NetworkManager changes and privileged IPv6/router helpers |

Modern Debian, Ubuntu, and LMDE releases ship `polkitd`; older Ubuntu releases use `policykit-1`. Either satisfies the dependency.

## Installation from Source

### System check

Verify OS support, required packages, and CLI tools without modifying anything:

```bash
chmod +x install.sh
./install.sh --check
```

### System-wide install (recommended)

```bash
./install.sh
```

Prompts for your administrator password, installs any missing packages via `apt`, registers **Connectite** in your application menu (window title: *Connectite for Linux*), and places a desktop shortcut if a `Desktop` directory exists.

### Per-user install

```bash
./install.sh --user
```

Installs Connectite into `~/.local` without installing system packages (exits with guidance if any system dependency is missing). Launch via `~/.local/bin/connectite` (ensure `~/.local/bin` is on your `PATH` if running from a terminal; the menu launcher uses the full path).

### Build the Debian package

```bash
chmod +x build-deb.sh
./build-deb.sh
sudo apt install ./connectite_1.3.14_all.deb
```

Remove a `.deb` install anytime with `sudo apt remove connectite`.

## Usage

Open **Connectite** from the application menu or run `connectite`:

1. Select your **WAN** (or choose no internet), then select your **LAN** interface.
2. Adjust **IP range and DNS** if needed before starting:
   - **IPv4 gateway**: Choose `10.42.0.1/24`, `192.168.137.1/24`, `192.168.42.1/24`, `172.16.42.1/24`, `10.10.10.1/24`, or enter a custom subnet.
   - **IPv4 DHCP pool**: Choose the standard range, the entire subnet (excluding the gateway), a 20-address block, or explicit start/end addresses.
   - **IPv6 prefix**: Follow the upstream prefix (for public IPv6 addressing), select `fd42:4242:4242::/64`, `fd00:10:42::/64`, or `fd12:3456:789a::/64`, or specify a custom `/64`.
   - **IPv6 DHCP pool**: Choose `::100–::1ff`, `::2–::ffff`, 20 addresses, or custom host bounds.
   - **DNS**: Keep DNS on this computer (for `.lan` resolution), or point clients to Cloudflare, Google, Quad9, or up to four custom DNS addresses.
3. For a **Wi-Fi LAN**, configure the SSID, security (**WPA2 Personal**, **WPA3 Personal**, **Enhanced Open**, or **Open**), band (**Automatic**, **2.4 GHz**, or **5 GHz**), channel (when a band is chosen), and passphrase (8–63 characters for WPA2/WPA3), or click **Show Wi-Fi QR** to display a scannable join code.
   - Connectite warns before taking over a Wi-Fi adapter that is currently carrying your WAN connection. Use Ethernet or a separate adapter for the WAN to keep it online.
4. Click **Start sharing**. Changes to ranges or DNS take effect on the next share start.

### Everyday Controls
- **Pinned devices**: Assign static leases and `.lan` names (e.g., `asus.lan`) by MAC address.
- **Stay awake while routing**: Prevents system suspend and lid-close sleep while a share is active.
- **Background behaviour**: When a share (or start/stop operation) is active and a system tray icon is visible, closing the window hides Connectite to the tray; otherwise closing exits cleanly. Left-click the tray icon to reopen the window; right-click for **Start**, **Stop**, **Help**, **About**, **Update**, and **Quit**.
- **Start sharing when I log in**: Available after your first share; automatically brings up the saved configuration on login.
- **Update & Stop**: **Update** downloads and installs the latest GitHub release without dropping an active share. **Stop sharing** returns the LAN adapter to normal NetworkManager control while keeping the window open; header or tray **Quit** stops sharing and exits.

### Status Page

While sharing is active, devices on the LAN can open `http://connectite.lan:53902/` (or the gateway IP, such as `http://10.42.0.1:53902/`; Connectite falls back to nearby ports and displays the active URL if `53902` is in use) once they obtain a lease. The page displays gateway details, laptop battery state, WAN route, and visible LAN clients never the Wi-Fi passphrase.

## Uninstall

```bash
chmod +x uninstall.sh
./uninstall.sh
```

Add `--user` for a per-user install. Removing Connectite stops the privileged IPv6/router helper, while any active NetworkManager IPv4 share remains up until stopped manually.

## Troubleshooting

- **Check reports an unsupported system**: Connectite reads `/etc/os-release` and expects `ID` or `ID_LIKE` to contain `debian`, `ubuntu`, `linuxmint`, or `lmde`.
- **Per-user install reports missing packages**: Run `./install.sh` so `apt` can install system dependencies.
- **Shared adapter stalls on "getting an address"**: Both sides are awaiting DHCP; press **Start sharing** so Connectite begins serving leases.
- **IPv6 reports "waiting for a prefix"**: Your upstream router has not delegated or advertised an IPv6 prefix yet.
- **DHCPv6 prompts for an administrator password**: Approve the Polkit dialogue so Connectite can bind privileged ports and manage IPv6 leases; it stays active even if the window is closed.
- **Downstream router receives an address, but clients behind it do not**: When upstream supplies a larger block (such as a `/62` or `/56`), Connectite delegates spare `/64` prefixes via DHCPv6-PD listed in the status line once the downstream router requests a prefix (`IA_PD`).
- **NetworkManager rejects configuration changes**: Ensure `polkitd` (or `policykit-1`) is installed, then log out and back in if it was just added.
- **Wi-Fi frequency appears blank**: Install `iw` (Connectite checks `PATH` and `/usr/sbin`).

