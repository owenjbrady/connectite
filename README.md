# Connectite for Linux

## Download

Get [connectite_1.3.10_all.deb](https://github.com/owenjbrady/connectite/releases/download/v1.3.10/connectite_1.3.10_all.deb) and install it:

```bash
sudo apt install ./connectite_1.3.10_all.deb
```

`apt` brings in the packages Connectite needs. When you want it gone, run `sudo apt remove connectite`.

You can build that same package from source, or use `./install.sh`. Both are covered further down.

You pick a WAN and a LAN, then start sharing.

The **WAN** is the connection this computer is already using. That can be Wi-Fi, Ethernet, or no internet at all. Pick it first. Traffic from the other devices goes out that way.

An Android phone works as the WAN too. Plug it in and turn USB tethering on. Connectite doesn't turn that on for you. It lists the phone as Android phone, and adds the model when the phone has one. Pick that, then use Wi-Fi or a different Ethernet adapter for the LAN. You'll usually just get IPv4 from the phone. A private IPv6 range on the LAN still works.

The **LAN** is the network Connectite sets up for those devices. Use any Ethernet adapter, or have this computer broadcast Wi-Fi. This computer is the gateway. It hands out addresses, names like connectite.lan, and a status page, and it sends their internet traffic out the WAN.

If you are feeding another router, plug the LAN adapter into that router's WAN port. Use two different adapters. The WAN adapter stays on the network it is already on. The LAN adapter becomes the new network. The computer stays awake the whole time it is routing, and if it's a laptop, even with the lid closed.

If you pick no internet, you still get the local network. Devices can reach this computer and each other. They just don't get out to the internet.

## Screenshots

In this one, the WAN is Home Wi-Fi and the LAN is Ethernet.

![The Connectite window while sharing over Ethernet. The WAN is Home Wi-Fi and the LAN is Ethernet.](docs/images/gui.png)

![Address ranges, DNS, and the sharing controls.](docs/images/gui-settings.png)

The other way around works too. Ethernet comes in, and Connectite broadcasts Wi-Fi. The broadcast settings show up once the LAN is a Wi-Fi adapter. This shot is using WPA2 Personal.

![Ethernet in, and a Wi-Fi broadcast out, with WPA2 Personal selected.](docs/images/gui-wifi.png)

While sharing is on, open http://connectite.lan/ from a device on the LAN. You'll see the gateway, the battery, the WAN, and the devices Connectite can see.

![The Connectite status page, with example addresses.](docs/images/status.png)

The installer is for LMDE, Debian, Ubuntu, and other Debian and Ubuntu derivatives. Other distributions aren't covered. You'll need NetworkManager, GTK 3, dnsmasq, and systemd.

The **Help** button in the window has the same guide.

## Packages

A system install and the `.deb` expect these packages:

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
| polkitd or policykit-1 | Lets your user change connections and start IPv6 DHCP |

Current Debian, Ubuntu, and LMDE ship `polkitd`. Older Ubuntu called it `policykit-1`. Either one is fine.

## Check this computer

From the source directory:

```bash
chmod +x install.sh
./install.sh --check
```

This prints the operating system and whether each package and command is there. It doesn't change anything. On a supported system that already has everything, it finishes cleanly.

## Install for everyone

```bash
./install.sh
```

It asks for your administrator password, installs the packages above, and adds **Connectite** to the application menu. The window title is Connectite for Linux. If you have a Desktop folder, it puts a shortcut there too.

## Install for the current user

```bash
./install.sh --user
```

This copies Connectite into your home directory. It doesn't install packages. If something is missing, it stops and tells you to run `./install.sh`. The command is `~/.local/bin/connectite`. Add `~/.local/bin` to `PATH` if your shell can't find `connectite`. The application menu uses the full path either way, so that still works.

## Debian package

```bash
chmod +x build-deb.sh
./build-deb.sh
sudo apt install ./connectite_1.3.10_all.deb
```

`apt` installs the same dependencies on LMDE, Debian, and Ubuntu. `sudo apt remove connectite` takes that install off.

## Use

Open **Connectite** from the application menu, or run `connectite`.

Pick the WAN first, then the LAN, then press **Start sharing**. No internet is fine for the WAN. The LAN still comes up as a private network. To feed another router, plug the LAN adapter into that router's WAN port.

You can pin a device so it keeps the same address, and give it a name like asus.lan. **Stay awake while routing** keeps the computer from sleeping when you close the lid. Closing the window or minimizing it puts Connectite in the tray, and sharing keeps running. Left-click the tray icon to open the window. Right-click it for Start, Stop, Help, About, Update, and Quit.

**Update** downloads the latest release from GitHub and opens it. A share that is already running stays up. Quit stops sharing and closes Connectite. **Stop sharing** puts the LAN adapter back on a normal connection and leaves the app open.

### Status page

While sharing is on, open a browser on a device that's on the LAN and go to http://connectite.lan/. The gateway address works too, such as http://10.42.0.1/ with the usual range.

The page isn't the Connectite window. The router serves it on the LAN. It shows the gateway, the battery, the WAN connection, and the devices Connectite can see. The Wi-Fi password isn't on it.

connectite.lan starts working once the device picks up a new address. Closing the window leaves the page up. Stop sharing and it goes away. The first time this starts, Connectite asks for an administrator password.

Open **IP range and DNS** before you start if you want something other than the defaults.

- For IPv4 you can use 10.42.0.1/24, 192.168.137.1/24, 192.168.42.1/24, 172.16.42.1/24, 10.10.10.1/24, or type your own.
- The IPv4 DHCP pool can be the standard range, the whole network except the gateway, 20 addresses, or a first and last address you pick.
- IPv6 can follow the prefix from the internet connection, or you can use fd42:4242:4242::/64, fd00:10:42::/64, fd12:3456:789a::/64, or type a /64. Taking it from the internet connection gives devices a public prefix. A range you pick yourself is a private IPv6 network.
- The IPv6 DHCP pool can be ::100–::1ff, ::2–::ffff, 20 addresses, or a first and last host you pick.
- DNS can stay on this computer, or you can use Cloudflare, Google, Quad9, or up to four addresses you enter.

If a share is already running, it keeps the ranges and DNS it started with. Stop it and start it again when you want a change to take effect.

The Wi-Fi name, encryption, frequency, channel, and password only show up when the LAN is a Wi-Fi adapter. That's the network Connectite is broadcasting. Encryption can be WPA2 Personal, WPA3 Personal, Enhanced Open, or Open. Frequency can be Automatic, 2.4 GHz, or 5 GHz. After you pick 2.4 GHz or 5 GHz, you can pick a channel too. WPA2 and WPA3 need a password of 8 to 63 characters. Enhanced Open and Open don't use one.

Broadcasting on the same Wi-Fi adapter as the WAN drops that connection. Use Ethernet for the WAN if you want to keep it. Connectite asks before it takes the adapter you're currently online with.

Turn on **Start sharing when I log in** after you've started a share once. Connectite brings that saved share up when you log in.

## Remove

```bash
chmod +x uninstall.sh
./uninstall.sh
```

For a user install, run `./uninstall.sh --user`. Taking the app off doesn't stop a share that's already running. Stop it in Connectite first, or leave it until you turn it off in NetworkManager.

## Troubleshooting

**The check says this system isn't supported.** Connectite reads `/etc/os-release`. It accepts LMDE, Debian, Ubuntu, and a derivative whose `ID` or `ID_LIKE` contains `debian`, `ubuntu`, `linuxmint`, or `lmde`.

**A user install says packages are missing.** Run `./install.sh` and let `apt` install them. A user install can't add system packages.

**The shared adapter sits on "getting an address".** Both sides are waiting for DHCP. Start sharing and Connectite will hand out addresses.

**IPv6 says it's waiting for a prefix.** The router upstream hasn't given this computer a prefix yet.

**DHCPv6 asks for an administrator password.** Approve it. Connectite keeps listening for IPv6 DHCP until you press Stop sharing. Closing the window doesn't stop that.

**A router on the LAN has an address, but the devices behind it don't.** If upstream handed over a bigger block, such as a /62 or a /56, IPv6 DHCP can give that router one of the spare prefixes. The status line lists them. The router has to ask for a prefix. Connectite won't assign one until it does.

**NetworkManager won't take a change.** Your user needs polkit, from `polkitd` or `policykit-1`. The system installer puts it in. If that happened while you were logged in, log out and back in.

**The frequency is blank.** Install `iw`. Connectite looks for it on `PATH` and in `/usr/sbin`.


