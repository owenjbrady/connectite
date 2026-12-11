# Connectite for Linux

Connectite is an easy software router for LMDE, Debian, and Ubuntu. It lets this computer share a connection with other devices.

## Download

The package is [connectite_1.3_all.deb](https://github.com/owenjbrady/connectite/releases/download/v1.3/connectite_1.3_all.deb).

```bash
sudo apt install ./connectite_1.3_all.deb
```

`apt` installs the packages Connectite needs. Remove it later with `sudo apt remove connectite`.

You can also build that package from the source, or run `./install.sh`. Those steps are further down.

You pick two sides, then start.

The **WAN** is the connection this computer already has. That might be Wi-Fi, an Ethernet cable, or no internet at all. Choose it first. When devices need the internet, their traffic leaves through the WAN.

The **LAN** is the network Connectite creates. Choose any Ethernet adapter, or a Wi-Fi broadcast, for the devices that will use it. Connectite is their gateway. It gives them addresses, names such as connectite.lan, a clock, and a status page, and it sends their internet traffic out the WAN.

To feed another router, plug the LAN adapter into that router's WAN port. Use two different adapters. The WAN adapter stays on its current network. The LAN adapter becomes the new network. The computer stays awake while routing, including with the lid closed.

Choose no internet when the LAN should stand on its own. Devices can still reach this computer and each other.

## Examples

Orange is the WAN, blue is this computer, and green is the LAN.

### Share Wi-Fi with another router

![A laptop stays on Wi-Fi. An Ethernet adapter is the LAN, plugged into another router's WAN port.](docs/images/wifi-to-router.png)

The computer stays on the Wi-Fi it already has. Plug a different Ethernet adapter into the other router's WAN port.

### Turn Ethernet into a Wi-Fi network

![An Ethernet cable is the WAN. This computer broadcasts a Wi-Fi LAN for phones and laptops.](docs/images/ethernet-to-wifi.png)

The cable is the connection coming in. Phones and laptops join the Wi-Fi broadcast.

### A private network, with no internet

![No WAN. This computer is the gateway, and devices on the LAN reach it and each other.](docs/images/local-only.png)

The LAN still starts. Devices can open http://connectite.lan/ while sharing is running.

### Hardware

![This computer, a WAN adapter, a different LAN adapter, and the devices or router on that LAN.](docs/images/hardware.png)

A built-in Ethernet port and a USB Ethernet adapter both work. Connectite shows each one by its adapter name.

The installer covers LMDE, Debian, Ubuntu, and other Debian and Ubuntu derivatives. Other distributions are not covered. Connectite needs NetworkManager, GTK 3, dnsmasq, and systemd.

Press **Help** in the Connectite window for the same guide while the app is open.

## Packages

A system install and the `.deb` package use these packages:

| Package | What it provides |
| --- | --- |
| python3 | Runs Connectite |
| python3-gi | Python access to GTK |
| gir1.2-gtk-3.0 | The window |
| gir1.2-gdkpixbuf-2.0 | The icon in the About window |
| network-manager | Connections, sharing, and Wi-Fi |
| dnsmasq-base | DHCP for a shared adapter |
| wpasupplicant | WPA2, WPA3, and Enhanced Open |
| wireless-regdb | Allowed Wi-Fi channels |
| iw | The frequency of the connected network |
| iproute2 | Routes, addresses, and connected devices |
| polkitd or policykit-1 | Lets the desktop user change connections, and start IPv6 DHCP |

Current Debian, Ubuntu, and LMDE use `polkitd`. Older Ubuntu releases use `policykit-1`. The installer accepts either one.

## Check this computer

From the source directory:

```bash
chmod +x install.sh
./install.sh --check
```

This prints the operating system and whether each package and command is present. It does not change the system. On a supported system with every package installed, it ends successfully.

## Install for everyone

```bash
./install.sh
```

The installer asks for an administrator password, installs the packages above, and adds **Connectite** to the application menu. The window title is Connectite for Linux. A shortcut is placed on the desktop when a Desktop folder exists.

## Install for the current user

```bash
./install.sh --user
```

This copies Connectite into the home directory and does not install packages. If a package or command is missing, it stops and asks you to run `./install.sh`. The command is `~/.local/bin/connectite`. Add `~/.local/bin` to `PATH` if the shell does not find `connectite`. The application menu uses the full path either way.

## Debian package

```bash
chmod +x build-deb.sh
./build-deb.sh
sudo apt install ./connectite_1.3_all.deb
```

`apt` installs the same dependencies on LMDE, Debian, and Ubuntu. Remove that install with `sudo apt remove connectite`.

## Use

Open **Connectite** from the application menu, or run `connectite`.

Choose the WAN first, then the LAN, then press **Start sharing**. The WAN can be no internet, and the LAN still comes up as a private network. To feed another router, plug the LAN adapter into that router's WAN port.

Pin a device to keep its address, and give it a name such as asus.lan. **Stay awake while routing** keeps the lid from suspending the computer. Closing the window leaves the router running. **Stop sharing** turns the LAN adapter back into a normal connection.

### Status page

While sharing is running, open a browser on a device that is on the LAN and go to http://connectite.lan/. You can also use the gateway address directly, such as http://10.42.0.1/ with the usual range.

That page is separate from the Connectite window. It shows the gateway, the battery, the WAN connection, and the devices Connectite can see. It does not show the Wi-Fi password.

The name works after the device takes a new address. Closing the window leaves the page up. Stop sharing takes it down. The first time this starts, Connectite asks for an administrator password.

Open **IP range and DNS** before starting if you want to change the defaults.

- IPv4 can be 10.42.0.1/24, 192.168.137.1/24, 192.168.42.1/24, 172.16.42.1/24, 10.10.10.1/24, or an address you type.
- The IPv4 DHCP pool can be the standard range, the whole network except the gateway, 20 addresses, or a first and last address you choose.
- IPv6 can stay on the prefix from the internet connection, or use fd42:4242:4242::/64, fd00:10:42::/64, fd12:3456:789a::/64, or a /64 you type. From the internet connection gives devices a public prefix. A range you choose is a private IPv6 network.
- The IPv6 DHCP pool can be ::100–::1ff, ::2–::ffff, 20 addresses, or a first and last host you choose.
- DNS can stay on this computer, or use Cloudflare, Google, Quad9, or up to four addresses you enter.

A share that is already running keeps its current ranges and DNS until you stop it and start it again.

**Wi-Fi broadcast** is the Wi-Fi network Connectite creates on the LAN. The name, encryption, frequency, channel, and password appear only when the LAN is a Wi-Fi adapter. Encryption can be WPA2 Personal, WPA3 Personal, Enhanced Open, or Open. Frequency can be Automatic, 2.4 GHz, or 5 GHz. After you pick 2.4 GHz or 5 GHz, you can also pick a channel. WPA2 and WPA3 ask for a password of 8 to 63 characters. Enhanced Open and Open do not.

A Wi-Fi broadcast on the same adapter as the WAN disconnects that Wi-Fi. Put the WAN on an Ethernet adapter instead. Connectite asks before it uses the adapter that is currently online.

Turn on **Start sharing when I log in** after a share has been started once. Connectite starts that saved share at login.

## Remove

```bash
chmod +x uninstall.sh
./uninstall.sh
```

For a user install, run `./uninstall.sh --user`. Removing the app does not stop a share that is already running. Stop it in Connectite first, or leave it up until you turn it off in NetworkManager.

## Troubleshooting

**The check says this system is not supported.** Connectite reads `/etc/os-release` and accepts LMDE, Debian, Ubuntu, and a derivative whose `ID` or `ID_LIKE` contains `debian`, `ubuntu`, `linuxmint`, or `lmde`.

**A user install lists missing packages.** Run `./install.sh` so `apt` can install them. A user install cannot add system packages.

**The shared adapter stays on "getting an address".** Both ends are waiting for DHCP. Start sharing and Connectite hands out addresses.

**IPv6 says it is waiting for a prefix.** The upstream router has not delegated a prefix to this computer yet.

**DHCPv6 asks for an administrator password.** Approve the prompt. Connectite then listens for IPv6 DHCP until you press Stop sharing. Closing the window does not stop it.

**A router on the LAN has an address, but the devices behind it do not.** IPv6 DHCP hands that router one of the spare prefixes when upstream delegated a larger block, such as a /62 or a /56. The status line lists those prefixes. The router has to request a prefix. Connectite cannot assign one until it asks.

**NetworkManager refuses a change.** The desktop user needs polkit, from `polkitd` or `policykit-1`. The system installer installs it. Log out and back in if the permission was added while you were logged in.

**The frequency is blank.** Install `iw`. Connectite looks for it on `PATH` and in `/usr/sbin`.
