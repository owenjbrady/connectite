# Connectite for Linux

Connectite is an easy software router for Debian-based Linux systems. Pick a **WAN** (your internet connection) and a **LAN** (the network you want to share out), and Connectite handles IPv4 and IPv6 addresses, DHCP, prefix delegation, local `.lan` names, NTP, and NAT so other devices, or even another router, can get online through this computer.

## Download

Get [connectite_1.3.15_all.deb](https://github.com/owenjbrady/connectite/releases/download/v1.3.15/connectite_1.3.15_all.deb) and install it:

```bash
sudo apt install ./connectite_1.3.15_all.deb
```

`apt` installs the required packages for you. To remove it later, run `sudo apt remove connectite`. You can also build the `.deb` from source or install with `./install.sh`, both covered below.

## How it works

You pick a **WAN** and a **LAN**, then start sharing.

The **WAN** is the connection this computer already uses: Wi-Fi, Ethernet, a USB-tethered Android phone, or **No internet** for a local-only network. Traffic from LAN devices goes out through the WAN.

For an Android phone, plug it in over USB and turn on USB tethering on the phone. Connectite doesn't turn tethering on for you. It lists the phone as `Android phone` (with the model name when available) and leaves Wi-Fi or another Ethernet port open for the LAN. Phone tethering usually only gives IPv4, though a private IPv6 range on the LAN still works fine.

The **LAN** is the network Connectite sets up on an Ethernet adapter or a Wi-Fi broadcast. This computer acts as the gateway, handing out IPv4 and IPv6 addresses, local `.lan` names like `connectite.lan`, NTP time, and a status page.

If you are feeding another router, plug the LAN Ethernet adapter into that router's WAN port. Keep WAN and LAN on separate adapters so your upstream connection stays up. When **Stay awake while routing** is turned on, Connectite keeps the computer awake even if a laptop lid is closed.

If you pick no internet, you still get a private local network. Connected devices can reach this computer and each other, just without internet access.

## Screenshots

Sharing a Home Wi-Fi WAN out over Ethernet:

![The Connectite window while sharing over Ethernet. The WAN is Home Wi-Fi and the LAN is Ethernet.](docs/images/gui.png)

![Address ranges, DNS, and the sharing controls.](docs/images/gui-settings.png)

Sharing an Ethernet WAN out as a WPA2 Personal Wi-Fi hotspot (broadcast settings show up once a Wi-Fi adapter is selected as the LAN):

![Ethernet in, and a Wi-Fi broadcast out, with WPA2 Personal selected.](docs/images/gui-wifi.png)

While sharing is on, open `http://connectite.lan:53902/` from a device on the LAN to see the gateway addresses, battery status, WAN connection, and connected devices:

![The Connectite status page, with example addresses.](docs/images/status.png)

## Supported systems and packages

Connectite supports LMDE, Debian, Ubuntu, and derivatives that use NetworkManager, GTK 3, dnsmasq, and systemd. Other distributions aren't supported.

| Package | What it does |
| --- | --- |
| `python3` | Runs Connectite |
| `python3-gi` | Python bindings for GTK |
| `gir1.2-gtk-3.0` | Window and controls |
| `gir1.2-gdkpixbuf-2.0` | Icon in the About window |
| `network-manager` | Connections, NAT sharing, and Wi-Fi AP mode |
| `dnsmasq-base` | IPv4 DHCP and local DNS for shared adapters |
| `wpasupplicant` | WPA2, WPA3, and Enhanced Open authentication |
| `wireless-regdb` | Allowed Wi-Fi channels by region |
| `iw` | Wireless band and frequency info |
| `iproute2` | Routes, addresses, and connected devices |
| `polkitd` or `policykit-1` | Lets your user change NetworkManager settings and run the IPv6/router helper |

Current Debian, Ubuntu, and LMDE releases ship `polkitd`, while older Ubuntu releases use `policykit-1`. Either one works.

## Install from source

### Check this computer

Check OS support, installed packages, and CLI tools without changing anything:

```bash
chmod +x install.sh
./install.sh --check
```

### System-wide install (recommended)

```bash
./install.sh
```

This asks for your administrator password, installs any missing packages with `apt`, adds **Connectite** to the application menu (window title: `Connectite for Linux`), and puts a shortcut on the Desktop if you have a `Desktop` folder.

### Per-user install

```bash
./install.sh --user
```

This installs Connectite into `~/.local` without installing system packages, and stops with a message if anything is missing. Launch it with `~/.local/bin/connectite`. Add `~/.local/bin` to `PATH` if you want to run `connectite` from a terminal; the menu launcher uses the full path either way.

### Build the Debian package

```bash
chmod +x build-deb.sh
./build-deb.sh
sudo apt install ./connectite_1.3.15_all.deb
```

To remove a `.deb` install later, run `sudo apt remove connectite`.

## Usage

Open **Connectite** from the application menu or run `connectite`:

1. Pick your **WAN** (or choose no internet), then pick your **LAN** adapter.
2. Open **IP range and DNS** before starting if you want to change the defaults:
   - **IPv4 gateway**: `10.42.0.1/24`, `192.168.137.1/24`, `192.168.42.1/24`, `172.16.42.1/24`, `10.10.10.1/24`, or a custom subnet.
   - **IPv4 DHCP pool**: standard range, whole subnet except the gateway, 20 addresses, or custom start and end addresses.
   - **IPv6 prefix**: follow the upstream connection for public IPv6 addresses, pick `fd42:4242:4242::/64`, `fd00:10:42::/64`, or `fd12:3456:789a::/64`, or type a custom `/64`.
   - **IPv6 DHCP pool**: `::100` to `::1ff`, `::2` to `::ffff`, 20 addresses, or custom host bounds.
   - **DNS**: keep DNS on this computer (for `.lan` names), or use Cloudflare, Google, Quad9, or up to four custom DNS addresses.
3. For a **Wi-Fi LAN**, set the network name (SSID), security (**WPA2 Personal**, **WPA3 Personal**, **Enhanced Open**, or **Open**), band (**Automatic**, **2.4 GHz**, or **5 GHz**), channel (once you pick a band), and password (8 to 63 characters for WPA2/WPA3). Click **Show Wi-Fi QR** if you want a QR code phones can scan to join.
   - Connectite warns before taking over a Wi-Fi adapter that is already carrying your WAN connection. Use Ethernet or a second adapter for WAN if you want to keep it online.
4. Click **Start sharing**. Any changes to ranges or DNS take effect the next time you start sharing.

### Everyday controls

- **Pinned devices**: give a device a fixed IP address and a `.lan` name (like `asus.lan`) by MAC address.
- **Stay awake while routing**: keeps the computer from sleeping or suspending when you close the lid while a share is running.
- **Closing the window**: when a share (or start/stop) is running and a tray icon is visible, closing the window hides Connectite to the tray. Otherwise closing exits the app. Left-click the tray icon to reopen the window, or right-click for **Start**, **Stop**, **Help**, **About**, **Update**, and **Quit**.
- **Start sharing when I log in**: turns on after your first share and brings up your saved share when you log in.
- **Update, Stop, and Quit**: **Update** downloads and installs the latest GitHub release without dropping a running share. **Stop sharing** returns the LAN adapter to NetworkManager and keeps the window open. **Quit** (in the header or tray) stops sharing and closes Connectite.

### Status page

While sharing is running, devices on the LAN can open `http://connectite.lan:53902/` (or the gateway IP, like `http://10.42.0.1:53902/`) once they get an address. If port `53902` is already taken, Connectite picks a nearby port and shows the active URL in the window. The page shows gateway details, laptop battery, WAN connection, and connected LAN devices. It never shows the Wi-Fi password.

## Uninstall

```bash
chmod +x uninstall.sh
./uninstall.sh
```

Add `--user` for a per-user install. Removing Connectite stops the privileged IPv6/router helper, while any active NetworkManager IPv4 share stays up until you stop it yourself.

## Troubleshooting

**The check says this system isn't supported.** Connectite reads `/etc/os-release` and checks that `ID` or `ID_LIKE` contains `debian`, `ubuntu`, `linuxmint`, or `lmde`.

**A per-user install says packages are missing.** Run `./install.sh` so `apt` can install the required system packages.

**The shared adapter sits on "getting an address".** Both sides are waiting for DHCP. Press **Start sharing** so Connectite starts handing out addresses.

**IPv6 says it's waiting for a prefix.** Your upstream router hasn't delegated or advertised an IPv6 prefix yet.

**DHCPv6 asks for an administrator password.** Approve the polkit prompt so Connectite can open the needed ports and hand out IPv6 leases. It keeps running even if you close the window.

**A router on the LAN has an address, but devices behind it don't.** If upstream hands over a bigger block (such as a `/62` or `/56`), Connectite delegates spare `/64` prefixes over DHCPv6-PD once the downstream router asks for one (`IA_PD`). Available prefixes are listed in the status line.

**NetworkManager rejects changes.** Make sure `polkitd` (or `policykit-1`) is installed. If you just installed it, log out and back in.

**The Wi-Fi frequency is blank.** Install `iw`. Connectite checks `PATH` and `/usr/sbin`.
