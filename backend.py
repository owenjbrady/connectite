"""Starts and stops the LAN with NetworkManager.

The WAN is the connection this computer already has: Wi-Fi, Ethernet, a
USB Android phone, or no internet. The LAN is any Ethernet adapter, or a
Wi-Fi broadcast. This sets the address range, DNS, and pinned devices, then
asks the root helper for IPv6, the status page, and stay-awake. Stop sharing
puts the LAN adapter back on a normal DHCP client.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path

CONFIG_DIR = Path.home() / ".config" / "connectite"
SETTINGS_PATH = CONFIG_DIR / "settings.json"
STATE_PATH = CONFIG_DIR / "state.json"
DHCP6_ERROR = CONFIG_DIR / "dhcp6-error.txt"
DHCP6_STATUS = Path("/run/connectite/ipv6-dhcp.json")
ROUTER_STATUS = Path("/run/connectite/router.json")
LOCAL_WAN = "none"
LOCAL_IPV6 = "fd42:4242:4242::1/64"
# USB idVendor values for handsets. Dongle vendors stay ordinary Ethernet.
_PHONE_VENDORS = frozenset(
    {
        "18d1",  # Google
        "04e8",  # Samsung
        "22b8",  # Motorola
        "0bb4",  # HTC
        "2717",  # Xiaomi
        "2a70",  # OnePlus
        "22d9",  # OPPO
        "2d95",  # vivo
        "0fce",  # Sony
        "1004",  # LG
        "04c5",  # Fujitsu
        "04dd",  # Sharp
    }
)
_NIC_VENDORS = frozenset(
    {
        "0b95",  # ASIX
        "0bda",  # Realtek
        "0fe6",  # Davicom
        "9710",  # MosChip
        "2357",  # TP-Link
        "2001",  # D-Link
        "13b1",  # Linksys
        "0846",  # Netgear
        "0df6",  # Sitecom
        "07a6",  # ADMtek
        "7392",  # Edimax
    }
)
_PHONE_GENERIC = frozenset({"", "android", "rndis", "ncm", "linux", "gadget", "usb"})
_NOT_A_PHONE = re.compile(r"ethernet|gigabit|\blan\b|dock|adapter|ax881|rtl815", re.I)
DHCP6_LIBEXEC = (
    Path("/usr/local/libexec/connectite-ipv6-dhcp"),
    Path("/usr/libexec/connectite-ipv6-dhcp"),
)
OUI_PATH = Path("/usr/share/ieee-data/oui.txt")

NEIGH_STATES = {
    "REACHABLE",
    "STALE",
    "DELAY",
    "PROBE",
    "PERMANENT",
    "NOARP",
}
ACTIVATED_RE = re.compile(r"activated with '([0-9a-fA-F-]{36})'")
OUI_RE = re.compile(r"^([0-9A-F]{2}-[0-9A-F]{2}-[0-9A-F]{2})\s+\(hex\)\s+(.+?)\s*$")
MAC_RE = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")
LAN_NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$")


class ShareError(Exception):
    pass


def run(args, timeout=40):
    proc = subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    with _root_proc_lock:
        _active_procs.add(proc)
    try:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            _terminate_proc(proc)
            proc.communicate()
            raise ShareError("NetworkManager took too long to answer.") from exc
    finally:
        with _root_proc_lock:
            _active_procs.discard(proc)
    if proc.returncode != 0:
        detail = (stderr or stdout or "").strip()
        raise ShareError(detail or "NetworkManager refused the change.")
    return stdout


def split_nmcli(line):
    parts = []
    buf = []
    i = 0
    while i < len(line):
        if line[i] == "\\" and i + 1 < len(line):
            buf.append(line[i + 1])
            i += 2
            continue
        if line[i] == ":":
            parts.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(line[i])
        i += 1
    parts.append("".join(buf))
    return parts


def load_settings():
    defaults = {
        "source": "",
        "target": "",
        "ipv4": True,
        "ipv6": True,
        "address": "10.42.0.1/24",
        "dhcp_pool": "standard",
        "dhcp_start": "",
        "dhcp_end": "",
        "dns": "auto",
        "dns_custom": "",
        "ipv6_prefix": "auto",
        "ipv6_address": "",
        "ipv6_pool": "standard",
        "ipv6_start": "",
        "ipv6_end": "",
        "ssid": "Connectite",
        "password": "",
        "security": "wpa2",
        "band": "auto",
        "channel": "0",
        "autostart": False,
        "stay_awake": True,
        "reservations": [],
    }
    try:
        saved = json.loads(SETTINGS_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        saved = {}
    defaults.update({k: saved[k] for k in defaults if k in saved})
    if not isinstance(defaults.get("reservations"), list):
        defaults["reservations"] = []
    else:
        defaults["reservations"] = [row for row in defaults["reservations"] if isinstance(row, dict)]
    return defaults


def save_settings(settings):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    SETTINGS_PATH.write_text(json.dumps(settings, indent=2) + "\n")
    SETTINGS_PATH.chmod(0o600)


def load_state():
    try:
        return json.loads(STATE_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def save_state(state):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if state is None:
        STATE_PATH.unlink(missing_ok=True)
        return
    STATE_PATH.write_text(json.dumps(state, indent=2) + "\n")
    STATE_PATH.chmod(0o600)


def parse_share_address(text):
    raw = (text or "").strip()
    try:
        iface = ipaddress.ip_interface(raw)
    except ValueError as exc:
        raise ShareError("Use an address such as 10.42.0.1/24.") from exc
    if not isinstance(iface.ip, ipaddress.IPv4Address):
        raise ShareError("The share address must be IPv4, such as 10.42.0.1/24.")
    if iface.network.prefixlen < 16 or iface.network.prefixlen > 28:
        raise ShareError("Use a prefix between /16 and /28, such as 10.42.0.1/24.")
    if iface.ip in (iface.network.network_address, iface.network.broadcast_address):
        raise ShareError("Use a host address, such as 10.42.0.1/24.")
    return f"{iface.ip}/{iface.network.prefixlen}"


ADDRESS_PRESETS = (
    ("10.42.0.1/24", "10.42.0.1/24"),
    ("192.168.137.1/24", "192.168.137.1/24"),
    ("192.168.42.1/24", "192.168.42.1/24"),
    ("172.16.42.1/24", "172.16.42.1/24"),
    ("10.10.10.1/24", "10.10.10.1/24"),
    ("custom", "Custom"),
)
POOL_OPTIONS = (
    ("standard", "Standard"),
    ("wide", "Entire network"),
    ("small", "20 addresses"),
    ("custom", "Custom"),
)
DNS_OPTIONS = (
    ("auto", "This computer"),
    ("cloudflare", "Cloudflare"),
    ("google", "Google"),
    ("quad9", "Quad9"),
    ("custom", "Custom"),
)
IPV6_PRESETS = (
    ("auto", "From the internet connection"),
    ("fd42:4242:4242::1/64", "fd42:4242:4242::/64"),
    ("fd00:10:42::1/64", "fd00:10:42::/64"),
    ("fd12:3456:789a::1/64", "fd12:3456:789a::/64"),
    ("custom", "Custom"),
)
DNS_SERVERS = {
    "cloudflare": ("1.1.1.1", "1.0.0.1", "2606:4700:4700::1111", "2606:4700:4700::1001"),
    "google": ("8.8.8.8", "8.8.4.4", "2001:4860:4860::8888", "2001:4860:4860::8844"),
    "quad9": ("9.9.9.9", "149.112.112.112", "2620:fe::fe", "2620:fe::9"),
}
CLIENT_DNS_FILE = Path("/etc/NetworkManager/dnsmasq-shared.d/connectite.conf")


def dhcp_bounds(cidr, pool="standard", start_text="", end_text=""):
    address = parse_share_address(cidr)
    iface = ipaddress.ip_interface(address)
    hosts = list(iface.network.hosts())
    usable = [host for host in hosts if host != iface.ip]
    if not usable:
        raise ShareError("That network has no addresses left for DHCP.")
    pool = pool or "standard"
    if pool == "custom":
        try:
            start = ipaddress.IPv4Address((start_text or "").strip())
            end = ipaddress.IPv4Address((end_text or "").strip())
        except ValueError as exc:
            raise ShareError(
                "Enter the first and last DHCP addresses, such as 10.42.0.10 and 10.42.0.50."
            ) from exc
        if start not in iface.network or end not in iface.network:
            raise ShareError("The DHCP addresses have to be inside the shared network.")
        if start in (iface.network.network_address, iface.network.broadcast_address) or end in (
            iface.network.network_address,
            iface.network.broadcast_address,
        ):
            raise ShareError("The DHCP range cannot include the network or broadcast address.")
        if start == iface.ip or end == iface.ip:
            raise ShareError("The DHCP range cannot include the shared adapter address.")
        if int(start) > int(end):
            raise ShareError("The first DHCP address has to come before the last one.")
        return start, end
    if pool == "wide":
        return usable[0], usable[-1]
    if pool == "small":
        start = _standard_dhcp_start(iface, hosts)
        index = usable.index(start) if start in usable else 0
        window = usable[index : index + 20]
        return window[0], window[-1]
    if pool != "standard":
        raise ShareError("Choose a DHCP range.")
    return _standard_dhcp_start(iface, hosts), usable[-1]


def _standard_dhcp_start(iface, hosts):
    if iface.ip == hosts[0] and len(hosts) > 16:
        return hosts[9]
    start = hosts[0]
    if start == iface.ip and len(hosts) > 1:
        return hosts[1]
    return start


def dhcp_range(cidr):
    start, end = dhcp_bounds(cidr, "standard")
    return f"{start} – {end}"


def dns_servers(mode, custom=""):
    mode = mode or "auto"
    if mode == "auto":
        return [], []
    if mode in DNS_SERVERS:
        chosen = DNS_SERVERS[mode]
    elif mode == "custom":
        tokens = [part.strip() for part in (custom or "").replace(",", " ").split() if part.strip()]
        if not tokens:
            raise ShareError("Enter at least one DNS server, such as 1.1.1.1 or 2606:4700:4700::1111.")
        if len(tokens) > 4:
            raise ShareError("Use up to four DNS servers.")
        chosen = []
        for token in tokens:
            try:
                chosen.append(str(ipaddress.ip_address(token)))
            except ValueError as exc:
                raise ShareError(f"{token} is not a DNS server address.") from exc
    else:
        raise ShareError("Choose a DNS option.")
    v4 = [addr for addr in chosen if ipaddress.ip_address(addr).version == 4]
    v6 = [addr for addr in chosen if ipaddress.ip_address(addr).version == 6]
    return v4, v6


def format_dns_choice(v4, v6):
    servers = [str(addr) for addr in [*v4, *v6]]
    if not servers:
        return "This computer"
    return ", ".join(servers)


def _sysfs_text(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def usb_identity(iface, sysfs=None):
    """Driver and USB names for a network port. Empty when it is not USB."""
    root = Path(sysfs) if sysfs is not None else Path("/sys")
    link = root / "class" / "net" / iface / "device"
    try:
        device = link.resolve(strict=True)
    except OSError:
        return "", "", "", ""
    driver = ""
    try:
        driver_link = device / "driver"
        if driver_link.exists():
            driver = driver_link.resolve().name
    except OSError:
        driver = ""
    usb = device.parent if ":" in device.name else device
    return (
        driver,
        _sysfs_text(usb / "idVendor").lower(),
        _sysfs_text(usb / "manufacturer"),
        _sysfs_text(usb / "product"),
    )


def _phone_model(manufacturer, product):
    product = re.sub(r"[_\s]+android$", "", (product or "").strip(), flags=re.I).strip(" _")
    manufacturer = (manufacturer or "").strip()
    if product.lower() not in _PHONE_GENERIC and "rndis" not in product.lower():
        return product
    if manufacturer.lower() not in _PHONE_GENERIC:
        return manufacturer
    return ""


def android_phone_name(driver, vendor, manufacturer, product):
    """Model name, 'Android phone', or '' when this port is not a USB phone."""
    driver = os.path.basename(driver or "")
    vendor = (vendor or "").lower()
    if vendor in _NIC_VENDORS:
        return ""
    rndis = driver == "rndis_host"
    gadget = driver in {"cdc_ncm", "cdc_ether"}
    text = f"{manufacturer} {product}".lower()
    handset = vendor in _PHONE_VENDORS or "android" in text
    if gadget and _NOT_A_PHONE.search(product or ""):
        return ""
    if not rndis and not (gadget and handset):
        return ""
    return _phone_model(manufacturer, product) or "Android phone"


def adapter_chipsets():
    """Chipset names keyed by interface. The plain device list omits these fields."""
    try:
        text = run(
            [
                "nmcli",
                "-t",
                "-f",
                "GENERAL.DEVICE,GENERAL.DRIVER,GENERAL.VENDOR,GENERAL.PRODUCT",
                "device",
                "show",
            ]
        )
    except ShareError:
        return {}
    found = {}
    for block in _device_blocks(text):
        iface = block.get("GENERAL.DEVICE", "")
        if not iface:
            continue
        found[iface] = chipset_name(
            block.get("GENERAL.VENDOR", ""),
            block.get("GENERAL.PRODUCT", ""),
            block.get("GENERAL.DRIVER", ""),
        )
    return found


def android_tether(iface, sysfs=None):
    driver, vendor, manufacturer, product = usb_identity(iface, sysfs)
    return android_phone_name(driver, vendor, manufacturer, product)


_VENDOR_NOISE = re.compile(
    r"\b(corporation|corp|incorporated|inc|limited|ltd|company|co|semiconductor|"
    r"electronics|communications|technologies|technology|group)\b\.?",
    re.I,
)
_PRODUCT_TAILS = (
    " PCI Express Gigabit Ethernet Controller",
    " Gigabit Ethernet Controller",
    " Ethernet Controller",
    " Network Connection",
    " Network Adapter",
    " Family Controller",
)


def chipset_name(vendor, product, driver=""):
    """Short chipset name for an adapter, such as Intel Dual Band Wireless-AC 7265."""
    text = product or ""
    text = re.sub(r"\[[^\]]*\]", " ", text)
    match = re.search(r"\(([^)]+)\)", text)
    if match:
        inner = " ".join(match.group(1).split())
        outer = " ".join(re.sub(r"\([^)]*\)", " ", text).split())
        text = inner if inner and (len(inner) >= len(outer) or any(ch.isdigit() for ch in inner)) else outer
    else:
        text = " ".join(text.split())
    for tail in _PRODUCT_TAILS:
        if text.endswith(tail) and len(text) > len(tail):
            text = text[: -len(tail)].strip()
            break
    text = text.strip(" -")
    short_vendor = " ".join(_VENDOR_NOISE.sub(" ", vendor or "").replace(",", " ").split())
    if text and short_vendor and short_vendor.lower() not in text.lower():
        text = f"{short_vendor} {text}"
    if text:
        return text
    if short_vendor:
        return short_vendor
    if driver and driver not in {"", "unknown"}:
        return driver
    return ""


def wan_iface(source):
    """Real WAN adapter, or '' when the LAN has no internet."""
    source = (source or "").strip()
    if source in {"", LOCAL_WAN}:
        return ""
    return source


def effective_ipv6_mode(mode, source):
    """A LAN with no internet gets a private prefix when IPv6 is left on automatic."""
    mode = mode or "auto"
    if wan_iface(source) or mode != "auto":
        return mode
    return LOCAL_IPV6


def normalize_mac(text):
    raw = (text or "").strip().lower().replace("-", ":")
    if not MAC_RE.match(raw):
        raise ShareError("Use a device MAC address such as 02:11:22:33:44:55.")
    return raw


def normalize_lan_name(text):
    name = (text or "").strip().lower().replace(" ", "")
    if not name:
        return ""
    if name.endswith(".lan"):
        name = name[: -len(".lan")]
    if not LAN_NAME_RE.match(name) or name == "connectite":
        raise ShareError("Use a short name such as asus. The device is then asus.lan.")
    return name


def normalize_reservations(items, cidr):
    """Pinned LAN addresses. Each MAC, address, and name is used once."""
    iface = ipaddress.ip_interface(parse_share_address(cidr))
    network = iface.network
    cleaned = []
    macs = set()
    ips = set()
    names = set()
    for item in items or []:
        if not isinstance(item, dict):
            raise ShareError("A pinned address is incomplete.")
        mac = normalize_mac(item.get("mac"))
        try:
            ip = ipaddress.IPv4Address(str(item.get("ip") or "").strip())
        except ValueError as exc:
            raise ShareError("A pinned address has to be an IPv4 address on the LAN.") from exc
        if ip not in network or ip in {network.network_address, network.broadcast_address, iface.ip}:
            raise ShareError(f"{ip} is outside the addresses devices can use.")
        name = normalize_lan_name(item.get("name"))
        if mac in macs or ip in ips or (name and name in names):
            raise ShareError("Each device, address, and name can be pinned once.")
        macs.add(mac)
        ips.add(ip)
        if name:
            names.add(name)
        cleaned.append({"mac": mac, "ip": str(ip), "name": name})
    return cleaned


def format_bytes(count):
    value = float(int(count))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1000 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1000
    return f"{int(count)} B"


def format_rate(bps):
    """Format bits/sec into a concise live throughput label."""
    rate = max(0.0, float(bps or 0.0))
    for unit in ("bps", "Kbps", "Mbps", "Gbps"):
        if rate < 1000.0 or unit == "Gbps":
            if unit == "bps":
                return f"{int(round(rate))} bps"
            return f"{rate:.1f} {unit}"
        rate /= 1000.0
    return "0 bps"


def _iface_bytes(iface):
    base = Path("/sys/class/net") / iface / "statistics"
    try:
        rx = int((base / "rx_bytes").read_text())
        tx = int((base / "tx_bytes").read_text())
    except (OSError, ValueError):
        return 0, 0
    return rx, tx


def _default_route():
    text = run(["ip", "-4", "route", "show", "default"])
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0] != "default" or "dev" not in parts:
            continue
        gateway = parts[2] if len(parts) > 2 and parts[1] == "via" else ""
        iface = parts[parts.index("dev") + 1]
        return iface, gateway
    return "", ""


def active_client_dns():
    """DNS addresses currently handed to shared clients."""
    v4 = []
    try:
        text = CLIENT_DNS_FILE.read_text()
    except OSError:
        text = ""
    for line in text.splitlines():
        if line.startswith("dhcp-option=option:dns-server,"):
            v4 = [part for part in line.split("dns-server,", 1)[1].split(",") if part]
            break
    v6 = []
    try:
        data = json.loads(DHCP6_STATUS.read_text())
    except (OSError, json.JSONDecodeError):
        data = {}
    if data.get("running") and data.get("dns_fixed"):
        v6 = [str(addr) for addr in data.get("dns") or []]
    return format_dns_choice(v4, v6)


def parse_ipv6_prefix(text):
    raw = (text or "").strip()
    if not raw:
        raise ShareError("Use an IPv6 prefix such as fd42:4242:4242::1/64.")
    if "/" not in raw:
        raw += "/64"
    try:
        iface = ipaddress.ip_interface(raw)
    except ValueError as exc:
        raise ShareError("Use an IPv6 prefix such as fd42:4242:4242::1/64.") from exc
    if not isinstance(iface.ip, ipaddress.IPv6Address):
        raise ShareError("The IPv6 range has to be an IPv6 prefix, such as fd42:4242:4242::1/64.")
    if iface.network.prefixlen != 64:
        raise ShareError("Use a /64 prefix, such as fd42:4242:4242::1/64.")
    if iface.ip.is_multicast or iface.ip.is_loopback or iface.ip.is_link_local or iface.ip.is_unspecified:
        raise ShareError("Use a global or private IPv6 address, such as fd42:4242:4242::1/64.")
    if iface.ip == iface.network.network_address:
        gateway = iface.network.network_address + 1
        return f"{gateway}/64"
    return f"{iface.ip}/64"


def ipv6_choice(mode, custom=""):
    """Concrete shared IPv6 address, or '' when the prefix comes from upstream."""
    mode = mode or "auto"
    if mode == "auto":
        return ""
    if mode == "custom":
        return parse_ipv6_prefix(custom)
    return parse_ipv6_prefix(mode)


def _ipv6_host_offset(prefix, text):
    raw = (text or "").strip()
    if "/" in raw:
        raw = raw.split("/", 1)[0]
    try:
        address = ipaddress.IPv6Address(raw)
    except ValueError as exc:
        raise ShareError("Enter IPv6 DHCP addresses such as ::100 and ::1ff.") from exc
    if prefix:
        network = ipaddress.ip_interface(prefix).network
        if address not in network and (int(address) >> 64) != 0:
            raise ShareError("The IPv6 DHCP addresses have to be inside the shared prefix.")
    elif (int(address) >> 64) != 0:
        raise ShareError(
            "While the prefix comes from the internet connection, enter the host part, such as ::100 and ::1ff."
        )
    return int(address) & ((1 << 64) - 1)


def ipv6_pool_bounds(prefix, pool="standard", start_text="", end_text=""):
    """Host offsets inside the /64. The gateway and the network address stay out."""
    prefix = prefix or ""
    pool = pool or "standard"
    gateway = 1
    if prefix:
        iface = ipaddress.ip_interface(prefix)
        gateway = int(iface.ip) - int(iface.network.network_address)

    def usable(start, end):
        if start in {0, gateway} or end in {0, gateway}:
            raise ShareError("The IPv6 DHCP range cannot include the shared adapter address.")
        if start > end:
            raise ShareError("The first IPv6 DHCP address has to come before the last one.")
        if end - start + 1 > 65536:
            raise ShareError("Use an IPv6 DHCP range of 65536 addresses or fewer.")
        return start, end

    if pool == "custom":
        return usable(_ipv6_host_offset(prefix, start_text), _ipv6_host_offset(prefix, end_text))
    if pool == "wide":
        start = 0x3 if gateway == 0x2 else 0x2
        return usable(start, 0xFFFF)
    if pool == "small":
        start = 0x101 if gateway == 0x100 else 0x100
        return usable(start, start + 19)
    if pool != "standard":
        raise ShareError("Choose an IPv6 DHCP range.")
    start = 0x101 if gateway == 0x100 else 0x100
    return usable(start, 0x1FF)


def format_ipv6_hosts(prefix, first, last):
    if not prefix:
        return f"::{first:x} – ::{last:x}"
    base = int(ipaddress.ip_interface(prefix).network.network_address)
    start = ipaddress.IPv6Address(base + first)
    end = ipaddress.IPv6Address(base + last)
    return f"{start} – {end}"


def network_preview(
    address,
    pool="standard",
    start_text="",
    end_text="",
    dns_mode="auto",
    dns_custom="",
    ipv6_mode="auto",
    ipv6_custom="",
    ipv6_pool="standard",
    ipv6_start="",
    ipv6_end="",
    ipv4_on=True,
    ipv6_on=True,
):
    """One line for the ranges that are actually switched on."""
    if not ipv4_on and not ipv6_on:
        return ""
    parts = []
    if ipv4_on:
        try:
            address = parse_share_address(address)
            start, end = dhcp_bounds(address, pool, start_text, end_text)
        except ShareError as exc:
            return str(exc)
        parts.append(f"IPv4 gateway {address}. DHCP {start} – {end}.")
    try:
        v4, v6 = dns_servers(dns_mode, dns_custom)
    except ShareError as exc:
        return str(exc)
    shown = []
    if ipv4_on:
        shown.extend(v4)
    if ipv6_on:
        shown.extend(v6)
    dns = "This computer" if not shown else ", ".join(shown)
    parts.append(f"DNS {dns}.")
    if not ipv6_on:
        return " ".join(parts)
    try:
        prefix = ipv6_choice(ipv6_mode, ipv6_custom)
        first, last = ipv6_pool_bounds(prefix, ipv6_pool, ipv6_start, ipv6_end)
    except ShareError as exc:
        return str(exc)
    if prefix:
        gateway = ipaddress.ip_interface(prefix).ip
        ipv6 = f"IPv6 gateway {gateway}. DHCP {format_ipv6_hosts(prefix, first, last)}."
    else:
        ipv6 = f"IPv6 prefix from the internet connection. DHCP {format_ipv6_hosts('', first, last)}."
    return f"{' '.join(parts)}\n{ipv6}"


def networks_from_routes(route_text):
    nets = []
    for line in route_text.splitlines():
        parts = line.split()
        if not parts or parts[0] == "default":
            continue
        try:
            nets.append(ipaddress.ip_network(parts[0], strict=False))
        except ValueError:
            continue
    return nets


def address_overlaps(cidr, route_text):
    share = ipaddress.ip_interface(cidr).network
    for net in networks_from_routes(route_text):
        if share.overlaps(net):
            return str(net)
    return ""


def parse_neigh(text):
    grouped = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 4 or "lladdr" not in parts:
            continue
        state = parts[-1]
        if state not in NEIGH_STATES:
            continue
        mac = parts[parts.index("lladdr") + 1].lower()
        addr = parts[0]
        row = grouped.setdefault(mac, {"mac": mac, "ipv4": [], "ipv6": [], "state": state})
        if ":" in addr:
            if not addr.lower().startswith("fe80:"):
                row["ipv6"].append(addr.split("%", 1)[0])
            elif not row["ipv6"]:
                row["link_local"] = addr.split("%", 1)[0]
        else:
            row["ipv4"].append(addr)
        if state == "REACHABLE":
            row["state"] = state
    clients = []
    for row in grouped.values():
        ipv6 = row["ipv6"] or ([row["link_local"]] if row.get("link_local") else [])
        clients.append(
            {
                "mac": row["mac"],
                "ipv4": ", ".join(row["ipv4"]),
                "ipv6": ", ".join(ipv6),
                "state": row["state"],
            }
        )
    clients.sort(key=lambda item: (item["ipv4"] == "", item["ipv4"], item["mac"]))
    return clients


def vendor_for(mac, cache):
    prefix = mac.upper().replace(":", "-")[:8]
    if prefix in cache:
        return cache[prefix]
    name = ""
    if OUI_PATH.exists():
        try:
            done = subprocess.run(
                ["grep", "-m", "1", "-i", f"^{prefix}", str(OUI_PATH)],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            done = None
        if done and done.stdout:
            match = OUI_RE.match(done.stdout.strip())
            if match:
                name = match.group(2).title() if match.group(2).isupper() else match.group(2)
                name = re.sub(
                    r"\s+(Computer|Corporation|Corp|Co|Ltd|Limited|Inc)\b.*$",
                    "",
                    name,
                    flags=re.IGNORECASE,
                ).strip()
    cache[prefix] = name or "Unknown device"
    return cache[prefix]


def _connection_fields(name, secrets=False):
    command = ["nmcli", "-t", "connection", "show", name]
    if secrets:
        command.insert(1, "-s")
    text = run(command)
    fields = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        fields.setdefault(key, [])
        fields[key].append(value.replace("\\:", ":"))
    return {key: ", ".join(values) for key, values in fields.items()}


def _device_blocks(text):
    blocks = []
    current = {}
    for line in text.splitlines():
        if not line.strip():
            if current:
                blocks.append(current)
                current = {}
            continue
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        current[key] = value.replace("\\:", ":")
    if current:
        blocks.append(current)
    return blocks


def _default_iface():
    try:
        text = run(["ip", "-4", "route", "show", "default"])
    except ShareError:
        return ""
    for line in text.splitlines():
        parts = line.split()
        if "dev" in parts:
            return parts[parts.index("dev") + 1]
    return ""


def _link_routes():
    try:
        return run(["ip", "-4", "route", "show", "scope", "link"])
    except ShareError:
        return ""


def _trusted_root_exec(path):
    try:
        info = path.stat()
    except OSError:
        return False
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == 0
        and (info.st_mode & 0o022) == 0
        and os.access(path, os.X_OK)
    )


def dhcp6_binary():
    found = [path for path in DHCP6_LIBEXEC if _trusted_root_exec(path)]
    if not found:
        return None
    return max(found, key=lambda path: path.stat().st_mtime)


def _dhcp6_pid_ok(pid):
    try:
        command = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode()
    except (OSError, ValueError):
        return False
    return "ipv6dhcp.py" in command or "connectite-ipv6-dhcp" in command


def udp6_port_open(port=547):
    try:
        text = Path("/proc/net/udp6").read_text()
    except OSError:
        return False
    want = f"{port:04x}"
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) > 1 and parts[1].rpartition(":")[2].lower() == want:
            return True
    return False


def dhcp6_status():
    try:
        data = json.loads(DHCP6_STATUS.read_text())
    except (OSError, json.JSONDecodeError):
        data = {}
    try:
        pid = int(data.get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    running = bool(data.get("running")) and _dhcp6_pid_ok(pid) and udp6_port_open()
    error = ""
    if not running:
        try:
            error = DHCP6_ERROR.read_text().strip()
        except OSError:
            error = ""
    return {
        "running": running,
        "iface": data.get("iface") or "",
        "range": (data.get("address_range") or "") if running else "",
        "prefixes": (data.get("prefix_label") or "") if running else "",
        "leases": (data.get("leases") or []) if running else [],
        "error": "" if running else error,
    }


def _write_dhcp6_error(message):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if message:
        DHCP6_ERROR.write_text(message + "\n")
        DHCP6_ERROR.chmod(0o600)
    else:
        DHCP6_ERROR.unlink(missing_ok=True)


_operation_lock = threading.Lock()
_epoch_lock = threading.Lock()
_operation_epoch = 0
_root_proc = None
_active_procs = set()
_root_proc_lock = threading.Lock()


def operation_epoch():
    with _epoch_lock:
        return _operation_epoch


def bump_operation_epoch():
    """Invalidate a start that is still finishing so Stop or Quit can take over."""
    global _operation_epoch
    with _epoch_lock:
        _operation_epoch += 1
        return _operation_epoch


def _terminate_proc(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            return
    for _ in range(10):
        if proc.poll() is not None:
            return
        time.sleep(0.05)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            return


def abort_root_prompt():
    """Close an administrator prompt and any in-flight command so Stop/Quit are never stuck."""
    with _root_proc_lock:
        proc = _root_proc
        others = list(_active_procs)
    for item in [proc, *others]:
        _terminate_proc(item)


def _pkexec(argv, timeout=180):
    if os.geteuid() == 0:
        run(argv, timeout=timeout)
        return
    proc = subprocess.Popen(
        ["pkexec", *argv],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    global _root_proc
    with _root_proc_lock:
        _root_proc = proc
    try:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            abort_root_prompt()
            proc.communicate()
            raise ShareError("IPv6 DHCP waited for an administrator password, then gave up.") from exc
    finally:
        with _root_proc_lock:
            if _root_proc is proc:
                _root_proc = None
    if proc.returncode != 0:
        detail = (stderr or stdout or "").strip()
        lowered = detail.lower()
        if (
            proc.returncode in {126, 127}
            or "dismissed" in lowered
            or "not authorized" in lowered
            or "authorization" in lowered
        ):
            raise ShareError(
                "IPv6 DHCP needs an administrator password. Approve the prompt and it keeps running with the share."
            )
        raise ShareError(detail or "IPv6 DHCP did not start.")


def _check_iface_name(name):
    if not name or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,15}", name):
        raise ShareError("IPv6 DHCP was given an unknown adapter.")
    if not (Path("/sys/class/net") / name).exists():
        raise ShareError("IPv6 DHCP was given an unknown adapter.")
    return name


def _dhcp6_program():
    source = Path(__file__).resolve().parent / "ipv6dhcp.py"
    binary = dhcp6_binary()
    stale = binary is not None and source.is_file() and source.stat().st_mtime > binary.stat().st_mtime + 1
    if binary is None or stale:
        if not source.is_file():
            raise ShareError("The IPv6 DHCP program is not installed.")
        _pkexec(["/usr/bin/python3", str(source), "--install-system"])
        binary = dhcp6_binary()
    if binary is None:
        raise ShareError("IPv6 DHCP did not install.")
    return binary


def apply_lan_dhcp(v4_servers, reservations, gateway):
    """Write LAN DHCP options. An empty request removes the file.

    Nothing is written when there is nothing to say and the file is already gone.
    """
    servers = [str(ipaddress.IPv4Address(addr)) for addr in v4_servers]
    gateway = str(ipaddress.IPv4Address(gateway)) if gateway else ""
    if not servers and not reservations and not gateway and not CLIENT_DNS_FILE.exists():
        return
    binary = _dhcp6_program()
    command = [str(binary), "--client-dns"]
    for addr in servers:
        command += ["--client-dns-server", addr]
    for row in reservations:
        command += ["--dhcp-host", f"{row['mac']},{row['ip']},{row.get('name') or ''}"]
    if gateway:
        command += ["--lan-gateway", gateway]
    _pkexec(command)


def _router_pid_ok(pid):
    if not pid or pid <= 0:
        return False
    try:
        command = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode()
    except OSError:
        return False
    return "--router" in command and ("ipv6dhcp.py" in command or "connectite-ipv6-dhcp" in command)


def router_status():
    try:
        data = json.loads(ROUTER_STATUS.read_text())
        pid = int(data.get("pid") or 0)
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return {"running": False}
    if not _router_pid_ok(pid):
        return {"running": False}
    data["running"] = True
    return data


def _write_router_error(message):
    path = CONFIG_DIR / "router-error.txt"
    if not message:
        path.unlink(missing_ok=True)
        return
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(str(message) + "\n")
    path.chmod(0o600)


def ensure_router(lan_ip, stay_awake=True):
    """Hold the machine awake and serve the status page."""
    lan_ip = str(ipaddress.IPv4Address(lan_ip)) if lan_ip else ""
    current = router_status()
    if (
        current.get("running")
        and (current.get("lan") or "") == lan_ip
        and bool(current.get("stay_awake")) == bool(stay_awake)
    ):
        _write_router_error("")
        return
    if current.get("running"):
        stop_router()
    binary = _dhcp6_program()
    command = [str(binary), "--router"]
    if lan_ip:
        command += ["--lan-address", lan_ip]
    if stay_awake:
        command.append("--stay-awake")
    _pkexec(command)
    for _ in range(20):
        if router_status().get("running"):
            _write_router_error("")
            return
        time.sleep(0.25)
    _write_router_error("The router services did not start.")
    raise ShareError("The router services did not start.")


def stop_router():
    if not router_status().get("running"):
        return
    binary = dhcp6_binary()
    if binary is None:
        return
    try:
        _pkexec([str(binary), "--router-stop"], timeout=40)
    except ShareError:
        return


def ensure_dhcp6(iface, upstream="", dns_v6=(), prefix="", host_first=0x100, host_last=0x1FF):
    iface = _check_iface_name(iface)
    upstream = _check_iface_name(upstream) if upstream and upstream != iface else ""
    current = dhcp6_status()
    if current["running"] and current["iface"] == iface:
        _write_dhcp6_error("")
        return
    binary = _dhcp6_program()
    command = [str(binary), "--iface", iface]
    if upstream:
        command += ["--upstream", upstream]
    if prefix:
        command += ["--prefix", prefix]
    command += ["--host-first", str(int(host_first)), "--host-last", str(int(host_last))]
    for addr in dns_v6:
        command += ["--dns", str(addr)]
    _pkexec(command)
    for _ in range(20):
        if dhcp6_status()["running"]:
            _write_dhcp6_error("")
            return
        time.sleep(0.25)
    _write_dhcp6_error("IPv6 DHCP did not start listening.")
    raise ShareError("IPv6 DHCP did not start listening.")


def stop_helpers():
    """Stop DHCPv6, router services, and clear dnsmasq config in one root call."""
    need = (
        dhcp6_status().get("running")
        or router_status().get("running")
        or CLIENT_DNS_FILE.exists()
    )
    if not need:
        return
    binary = dhcp6_binary()
    if binary is None:
        return
    try:
        _pkexec([str(binary), "--stop-all"], timeout=25)
    except ShareError:
        return


def stop_dhcp6():
    binary = dhcp6_binary()
    if binary is None:
        return
    try:
        data = json.loads(DHCP6_STATUS.read_text())
        pid = int(data.get("pid") or 0)
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return
    if not _dhcp6_pid_ok(pid):
        return
    try:
        _pkexec([str(binary), "--stop"], timeout=40)
    except ShareError:
        return


def _dnsmasq_range(iface):
    pid_path = Path(f"/run/nm-dnsmasq-{iface}.pid")
    try:
        pid = pid_path.read_text().strip()
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode()
    except OSError:
        return ""
    match = re.search(r"--dhcp-range=([^,\s]+),([^,\s]+)", cmdline)
    if not match:
        return ""
    return f"{match.group(1)} – {match.group(2)}"


def _tool(name):
    found = shutil.which(name)
    if found:
        return found
    for folder in ("/usr/sbin", "/sbin", "/usr/bin", "/bin"):
        candidate = Path(folder) / name
        if os.access(candidate, os.X_OK):
            return str(candidate)
    return name


def _link(iface):
    try:
        text = run([_tool("iw"), "dev", iface, "link"])
    except ShareError:
        return "", ""
    ssid = ""
    freq = ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("SSID:"):
            ssid = stripped.split(":", 1)[1].strip()
        elif stripped.startswith("freq:"):
            freq = stripped.split(":", 1)[1].strip()
    return ssid, _band_name(freq)


def _band_name(freq):
    try:
        mhz = float(str(freq).strip())
    except (TypeError, ValueError):
        return ""
    if mhz <= 0:
        return ""
    if mhz < 3000:
        return "2.4 GHz"
    if mhz < 6000:
        return "5 GHz"
    return "6 GHz"


def _ssid(iface):
    return _link(iface)[0]


SECURITY_IDS = ("wpa2", "wpa3", "owe", "open")
BAND_24 = (1, 6, 11, 2, 3, 4, 5, 7, 8, 9, 10, 12, 13)
BAND_5 = (36, 40, 44, 48, 149, 153, 157, 161, 165)


def normalize_security(value):
    security = (value or "wpa2").strip().lower()
    if security not in SECURITY_IDS:
        raise ShareError("Choose WPA2, WPA3, Enhanced Open, or Open.")
    return security


def normalize_band(value):
    band = (value or "auto").strip().lower().replace(" ", "")
    if band in {"", "auto", "automatic"}:
        return "auto"
    if band in {"bg", "2.4", "2.4ghz"}:
        return "bg"
    if band in {"a", "5", "5ghz"}:
        return "a"
    raise ShareError("Choose Automatic, 2.4 GHz, or 5 GHz.")


def normalize_channel(band, channel):
    if channel in (None, "", "0", 0, "auto"):
        number = 0
    else:
        try:
            number = int(channel)
        except (TypeError, ValueError) as exc:
            raise ShareError("Choose a channel, or leave it on Automatic.") from exc
    if band == "bg":
        allowed = set(BAND_24)
    elif band == "a":
        allowed = set(BAND_5)
    else:
        allowed = set(BAND_24) | set(BAND_5)
    if number and number not in allowed:
        raise ShareError("That channel is not available on the selected frequency.")
    if band == "auto" and number:
        band = "bg" if number <= 14 else "a"
    return band, number


def security_args(security, password):
    security = normalize_security(security)
    if security == "open":
        return []
    if security == "owe":
        return [
            "802-11-wireless-security.key-mgmt",
            "owe",
            "802-11-wireless-security.pmf",
            "3",
        ]
    if len(password or "") < 8:
        raise ShareError("The password must be at least 8 characters.")
    if len(password) > 63:
        raise ShareError("The password must be 63 characters or shorter.")
    if security == "wpa3":
        return [
            "802-11-wireless-security.key-mgmt",
            "sae",
            "802-11-wireless-security.psk",
            password,
            "802-11-wireless-security.pmf",
            "3",
        ]
    return [
        "802-11-wireless-security.key-mgmt",
        "wpa-psk",
        "802-11-wireless-security.psk",
        password,
        "802-11-wireless-security.proto",
        "rsn",
        "802-11-wireless-security.pairwise",
        "ccmp",
        "802-11-wireless-security.group",
        "ccmp",
        "802-11-wireless-security.pmf",
        "2",
    ]


def band_args(band, channel):
    band, number = normalize_channel(normalize_band(band), channel)
    if band == "auto":
        return []
    args = ["802-11-wireless.band", band]
    if number:
        args += ["802-11-wireless.channel", str(number)]
    return args


def describe_security(key_mgmt):
    return {
        "": "Open",
        "none": "Open",
        "wpa-psk": "WPA2 Personal",
        "sae": "WPA3 Personal",
        "owe": "Enhanced Open",
    }.get(key_mgmt or "", key_mgmt or "Open")


def describe_frequency(band, channel):
    try:
        number = int(channel or 0)
    except ValueError:
        number = 0
    name = {"a": "5 GHz", "bg": "2.4 GHz"}.get(band or "", "Automatic")
    if number:
        return f"{name}, channel {number}"
    return name


def _security_label(device, fields):
    if device["type"] != "wifi":
        return ""
    return describe_security(fields.get("802-11-wireless-security.key-mgmt", ""))


def _frequency_label(device, fields):
    if device["type"] != "wifi":
        return ""
    band = fields.get("802-11-wireless.band", "")
    channel = fields.get("802-11-wireless.channel", "") or "0"
    if band or channel not in {"", "0"}:
        label = describe_frequency(band, channel)
        if label != "Automatic":
            return label
    return device.get("freq") or ""


def _blank_nm(value):
    value = (value or "").strip()
    if value in {"", "--"}:
        return ""
    return value


def share_ip_args(
    address,
    pool,
    start_text,
    end_text,
    dns_mode,
    dns_custom,
    enable_ipv4,
    enable_ipv6,
    ipv6_mode="auto",
    ipv6_custom="",
    ipv6_pool="standard",
    ipv6_start="",
    ipv6_end="",
):
    """nmcli properties for the shared address, DHCP pool, and DNS.

    Also returns the IPv6 prefix (empty when it comes from the internet
    connection) and the DHCPv6 host offsets inside that /64.
    """
    v4, v6 = dns_servers(dns_mode, dns_custom) if enable_ipv4 or enable_ipv6 else ([], [])
    args = []
    v6_prefix = ""
    host_first, host_last = 0x100, 0x1FF
    if enable_ipv4:
        start, end = dhcp_bounds(address, pool, start_text, end_text)
        args += [
            "ipv4.method",
            "shared",
            "ipv4.addresses",
            address,
            "ipv4.gateway",
            "",
            "ipv4.shared-dhcp-range",
            f"{start},{end}",
        ]
    else:
        args += ["ipv4.method", "disabled", "ipv4.addresses", "", "ipv4.shared-dhcp-range", ""]
    if enable_ipv6:
        v6_prefix = ipv6_choice(ipv6_mode, ipv6_custom)
        host_first, host_last = ipv6_pool_bounds(v6_prefix, ipv6_pool, ipv6_start, ipv6_end)
        args += [
            "ipv6.method",
            "shared",
            "ipv6.may-fail",
            "yes",
            "ipv6.addresses",
            v6_prefix,
            "ipv6.gateway",
            "",
        ]
    else:
        args += ["ipv6.method", "disabled"]
    return args, v4, v6, v6_prefix, host_first, host_last


class Backend:
    def __init__(self):
        self._vendors = {}
        self._wan_cache = None
        self._lan_sample = None
        self._wan_sample = None

    @staticmethod
    def _live_rate(prev, now, down_bytes, up_bytes):
        if prev is None:
            return ""
        dt = now - prev[0]
        if dt <= 0.2 or down_bytes < prev[1] or up_bytes < prev[2]:
            return ""
        down_bps = (down_bytes - prev[1]) * 8.0 / dt
        up_bps = (up_bytes - prev[2]) * 8.0 / dt
        return f"↓ {format_rate(down_bps)}, ↑ {format_rate(up_bps)}  "

    def _wan_reaches(self, iface, gateway):
        key = (iface, gateway)
        now = time.time()
        if self._wan_cache and self._wan_cache[0] == key and now - self._wan_cache[1] < 15:
            return self._wan_cache[2]
        ok = False
        if iface and gateway:
            try:
                proc = subprocess.run(
                    ["ping", "-n", "-c", "1", "-W", "1", "-I", iface, gateway],
                    capture_output=True,
                    check=False,
                )
                ok = proc.returncode == 0
            except OSError:
                ok = False
        self._wan_cache = (key, now, ok)
        return ok

    def snapshot(self):
        devices_text = run(["nmcli", "-t", "device", "show"])
        chipsets = adapter_chipsets()
        devices = []
        for block in _device_blocks(devices_text):
            kind = block.get("GENERAL.TYPE", "")
            if kind not in {"wifi", "ethernet"}:
                continue
            iface = block.get("GENERAL.DEVICE", "")
            if not iface or iface.startswith("p2p-"):
                continue
            state = block.get("GENERAL.STATE", "")
            connected = state.startswith("100")
            ipv4 = block.get("IP4.ADDRESS[1]", "").split("/", 1)[0]
            ipv6 = ""
            for key, value in block.items():
                if key.startswith("IP6.ADDRESS") and not value.startswith("fe80:"):
                    ipv6 = value
                    break
            phone = android_tether(iface) if kind == "ethernet" else ""
            devices.append(
                {
                    "iface": iface,
                    "type": kind,
                    "state": "connected" if connected else state,
                    "connected": connected,
                    "connection": block.get("GENERAL.CONNECTION", "")
                    if block.get("GENERAL.CONNECTION") not in {"", "--"}
                    else "",
                    "ipv4": ipv4,
                    "ipv6_prefix": _prefix(ipv6),
                    "ssid": "",
                    "freq": "",
                    "phone": bool(phone),
                    "phone_name": "" if phone in {"", "Android phone"} else phone,
                    "chipset": chipsets.get(iface, ""),
                }
            )
            if kind == "wifi" and connected:
                ssid, freq = _link(iface)
                devices[-1]["ssid"] = ssid
                devices[-1]["freq"] = freq

        sharing = None
        for device in devices:
            if not device["connection"]:
                continue
            fields = _connection_fields(device["connection"])
            device["ipv4_method"] = fields.get("ipv4.method", "")
            device["ipv6_method"] = fields.get("ipv6.method", "")
            device["uuid"] = fields.get("connection.uuid", "")
            device["wifi_mode"] = fields.get("802-11-wireless.mode", "")
            shared = device["ipv4_method"] == "shared" or device["ipv6_method"] == "shared"
            if shared and sharing is None:
                dhcp = ""
                if device["ipv4_method"] == "shared":
                    dhcp = _dnsmasq_range(device["iface"])
                    if not dhcp and fields.get("ipv4.addresses"):
                        dhcp = dhcp_range(fields["ipv4.addresses"].split(",")[0].strip())
                sharing = {
                    "iface": device["iface"],
                    "type": device["type"],
                    "connection": device["connection"],
                    "uuid": device["uuid"],
                    "ipv4": device["ipv4_method"] == "shared",
                    "ipv6": device["ipv6_method"] == "shared",
                    "address": fields.get("ipv4.addresses", "").split(",")[0].strip(),
                    "dhcp": dhcp,
                    "dns": active_client_dns(),
                    "dhcp6": "",
                    "dhcp6_prefixes": "",
                    "dhcp6_running": False,
                    "dhcp6_error": "",
                    "ipv6_prefix": device["ipv6_prefix"],
                    "ssid": fields.get("802-11-wireless.ssid", "") or device["ssid"],
                    "wifi_mode": device["wifi_mode"],
                    "security_label": _security_label(device, fields),
                    "frequency_label": _frequency_label(device, fields),
                }
                wan_dev, wan_gw = _default_route()
                if not wan_dev or wan_dev == device["iface"]:
                    sharing["wan_iface"] = ""
                    sharing["wan_text"] = "WAN       local network only"
                else:
                    sharing["wan_iface"] = wan_dev
                    reached = self._wan_reaches(wan_dev, wan_gw)
                    via = f" via {wan_gw}" if wan_gw else ""
                    state = "passing traffic" if reached else "no reply from the gateway"
                    place = wan_dev
                    for item in devices:
                        if item["iface"] != wan_dev or not item.get("phone"):
                            continue
                        place = "Android phone"
                        if item.get("phone_name"):
                            place = f"{place} · {item['phone_name']}"
                        break
                    sharing["wan_text"] = f"WAN       {place}{via}  {state}"
                now = time.monotonic()
                lan_rx, lan_tx = _iface_bytes(device["iface"])
                lan_rate = self._live_rate(self._lan_sample, now, lan_tx, lan_rx)
                self._lan_sample = (now, lan_tx, lan_rx)
                sharing["traffic"] = (
                    f"LAN data  {lan_rate}(received {format_bytes(lan_rx)}, sent {format_bytes(lan_tx)} since boot)"
                    if lan_rate
                    else f"LAN data  received {format_bytes(lan_rx)}, sent {format_bytes(lan_tx)} since boot"
                )
                if sharing["wan_iface"]:
                    wan_rx, wan_tx = _iface_bytes(sharing["wan_iface"])
                    wan_rate = self._live_rate(self._wan_sample, now, wan_rx, wan_tx)
                    self._wan_sample = (now, wan_rx, wan_tx)
                    sharing["wan_data"] = (
                        f"WAN data  {wan_rate}(received {format_bytes(wan_rx)}, sent {format_bytes(wan_tx)} since boot)"
                        if wan_rate
                        else f"WAN data  received {format_bytes(wan_rx)}, sent {format_bytes(wan_tx)} since boot"
                    )
                else:
                    self._wan_sample = None
                info = router_status()
                sharing["page_url"] = ""
                if info.get("running"):
                    parts = []
                    if info.get("stay_awake"):
                        parts.append("awake")
                    if info.get("page"):
                        page_port = int(info.get("page_port") or 53902)
                        suffix = "" if page_port == 80 else f":{page_port}"
                        page_url = f"http://connectite.lan{suffix}/"
                        sharing["page_url"] = page_url
                        parts.append(f"status page {page_url}")
                    sharing["router_text"] = "Router    " + ", ".join(parts) if parts else "Router    running"
                else:
                    try:
                        sharing["router_error"] = (CONFIG_DIR / "router-error.txt").read_text().strip()
                    except OSError:
                        sharing["router_error"] = ""
        default_iface = _default_iface()
        clients = []
        if sharing:
            try:
                neigh = run(["ip", "neigh", "show", "dev", sharing["iface"]])
            except ShareError:
                neigh = ""
            for client in parse_neigh(neigh):
                client["vendor"] = vendor_for(client["mac"], self._vendors)
                clients.append(client)
            if sharing.get("ipv6"):
                info = dhcp6_status()
                if info["iface"] in {"", sharing["iface"]}:
                    sharing["dhcp6"] = info["range"]
                    sharing["dhcp6_prefixes"] = info["prefixes"]
                    sharing["dhcp6_running"] = info["running"]
                    sharing["dhcp6_error"] = info["error"]
                if info["running"] and info["iface"] == sharing["iface"]:
                    by_mac = {client["mac"]: client for client in clients}
                    for lease in info["leases"]:
                        mac = (lease.get("mac") or "").lower()
                        extra = [lease.get("ipv6") or ""]
                        extra.extend(lease.get("prefixes") or [])
                        extra = [part for part in extra if part]
                        if not mac:
                            continue
                        if mac in by_mac:
                            row = by_mac[mac]
                            have = {part.strip() for part in row["ipv6"].split(",") if part.strip()}
                            for part in extra:
                                if part not in have:
                                    row["ipv6"] = ", ".join(piece for piece in (row["ipv6"], part) if piece)
                                    have.add(part)
                        else:
                            clients.append(
                                {
                                    "mac": mac,
                                    "ipv4": "",
                                    "ipv6": ", ".join(extra),
                                    "state": "DHCP",
                                    "vendor": vendor_for(mac, self._vendors),
                                }
                            )
        return {
            "devices": devices,
            "default_iface": default_iface,
            "sharing": sharing,
            "clients": clients,
        }

    def start_wired(
        self,
        target,
        source,
        enable_ipv4,
        enable_ipv6,
        address,
        dhcp_pool="standard",
        dhcp_start="",
        dhcp_end="",
        dns_mode="auto",
        dns_custom="",
        ipv6_mode="auto",
        ipv6_custom="",
        ipv6_pool="standard",
        ipv6_start="",
        ipv6_end="",
        reservations=None,
        stay_awake=True,
        on_up=None,
    ):
        epoch = operation_epoch()
        ipv6_mode = effective_ipv6_mode(ipv6_mode, source)
        source = wan_iface(source)
        self._check_choice(target, source, enable_ipv4, enable_ipv6)
        clean = []
        gateway = ""
        if enable_ipv4:
            address = parse_share_address(address)
            clash = address_overlaps(address, _link_routes())
            if clash:
                raise ShareError(
                    f"{address} overlaps {clash}, which is already used on this computer."
                )
            clean = normalize_reservations(reservations or [], address)
            gateway = address.split("/", 1)[0]
        ip_args, v4_dns, v6_dns, v6_prefix, host_first, host_last = share_ip_args(
            address,
            dhcp_pool,
            dhcp_start,
            dhcp_end,
            dns_mode,
            dns_custom,
            enable_ipv4,
            enable_ipv6,
            ipv6_mode,
            ipv6_custom,
            ipv6_pool,
            ipv6_start,
            ipv6_end,
        )
        if v6_prefix:
            clash = address_overlaps(v6_prefix, _link_routes())
            if clash:
                raise ShareError(f"{v6_prefix} overlaps {clash}, which is already used on this computer.")
        with _operation_lock:
            if operation_epoch() != epoch:
                return
            apply_lan_dhcp(v4_dns if enable_ipv4 else [], clean, gateway)
            source_restore = self._prefer_source(source, target)
            uuid, created, previous = self._prepare_ethernet(target, enable_ipv4, enable_ipv6, address, ip_args)
            run(["nmcli", "connection", "up", uuid])
            save_state(
                {
                    "kind": "wired",
                    "uuid": uuid,
                    "created": created,
                    "restore": previous,
                    "source_restore": source_restore,
                }
            )
        if operation_epoch() != epoch:
            return
        if on_up is not None:
            on_up()
        with _operation_lock:
            if operation_epoch() != epoch:
                return
            self._sync_dhcp6(target, source, enable_ipv6, v6_dns, v6_prefix, host_first, host_last)
            if operation_epoch() != epoch:
                return
            self._sync_router(gateway, stay_awake)

    def start_hotspot(
        self,
        target,
        source,
        ssid,
        password,
        enable_ipv4,
        enable_ipv6,
        address,
        allow_same_radio=False,
        security="wpa2",
        band="auto",
        channel="0",
        dhcp_pool="standard",
        dhcp_start="",
        dhcp_end="",
        dns_mode="auto",
        dns_custom="",
        ipv6_mode="auto",
        ipv6_custom="",
        ipv6_pool="standard",
        ipv6_start="",
        ipv6_end="",
        reservations=None,
        stay_awake=True,
        on_up=None,
    ):
        epoch = operation_epoch()
        ipv6_mode = effective_ipv6_mode(ipv6_mode, source)
        source = wan_iface(source)
        self._check_choice(target, source, enable_ipv4, enable_ipv6, allow_same_radio)
        ssid = (ssid or "").strip()
        if not ssid:
            raise ShareError("Enter a network name.")
        if len(ssid.encode()) > 32:
            raise ShareError("The network name must be 32 bytes or shorter.")
        security = normalize_security(security)
        radio = band_args(band, channel)
        secret = security_args(security, password)
        clean = []
        gateway = ""
        if enable_ipv4:
            address = parse_share_address(address)
            clash = address_overlaps(address, _link_routes())
            if clash:
                raise ShareError(
                    f"{address} overlaps {clash}, which is already used on this computer."
                )
            clean = normalize_reservations(reservations or [], address)
            gateway = address.split("/", 1)[0]
        ip_args, v4_dns, v6_dns, v6_prefix, host_first, host_last = share_ip_args(
            address,
            dhcp_pool,
            dhcp_start,
            dhcp_end,
            dns_mode,
            dns_custom,
            enable_ipv4,
            enable_ipv6,
            ipv6_mode,
            ipv6_custom,
            ipv6_pool,
            ipv6_start,
            ipv6_end,
        )
        if v6_prefix:
            clash = address_overlaps(v6_prefix, _link_routes())
            if clash:
                raise ShareError(f"{v6_prefix} overlaps {clash}, which is already used on this computer.")
        with _operation_lock:
            if operation_epoch() != epoch:
                return
            apply_lan_dhcp(v4_dns if enable_ipv4 else [], clean, gateway)
            source_restore = self._prefer_source(source, target)
            uuid = ""
            try:
                uuid = self._add_hotspot(
                    target,
                    ssid,
                    enable_ipv4,
                    enable_ipv6,
                    address if enable_ipv4 else "",
                    radio,
                    secret,
                    ip_args,
                )
                run(["nmcli", "connection", "up", uuid], timeout=60)
            except Exception:
                if uuid:
                    subprocess.run(
                        ["nmcli", "connection", "delete", uuid],
                        check=False,
                        capture_output=True,
                    )
                if source_restore:
                    try:
                        self._restore_source(source_restore)
                    except ShareError:
                        pass
                raise
            save_state(
                {
                    "kind": "hotspot",
                    "uuid": uuid,
                    "created": True,
                    "restore": None,
                    "source_restore": source_restore,
                }
            )
        if operation_epoch() != epoch:
            return
        if on_up is not None:
            on_up()
        with _operation_lock:
            if operation_epoch() != epoch:
                return
            self._sync_dhcp6(target, source, enable_ipv6, v6_dns, v6_prefix, host_first, host_last)
            if operation_epoch() != epoch:
                return
            self._sync_router(gateway, stay_awake)

    def connect_wifi(self, iface, ssid, password, security="wpa2", band="auto", channel="0"):
        iface = (iface or "").strip()
        if not iface:
            raise ShareError("No Wi-Fi adapter is available.")
        ssid = (ssid or "").strip()
        if not ssid:
            raise ShareError("Enter a network name.")
        if len(ssid.encode()) > 32:
            raise ShareError("The network name must be 32 bytes or shorter.")
        security = normalize_security(security)
        band, number = normalize_channel(normalize_band(band), channel)
        secret = security_args(security, password)
        if self.snapshot().get("sharing"):
            raise ShareError("Stop sharing before connecting to a Wi-Fi network.")
        uuid = self._find_wifi_profile(iface, ssid)
        created = not uuid
        saved = None
        if created:
            uuid = self._add_wifi_client(iface, ssid, security, secret, band, number)
        else:
            saved = self._wifi_settings(uuid)
            self._apply_radio(uuid, band, number)
            self._apply_security(uuid, security, secret)
            run(
                [
                    "nmcli",
                    "connection",
                    "modify",
                    uuid,
                    "connection.autoconnect",
                    "yes",
                    "802-11-wireless.mode",
                    "infrastructure",
                ]
            )
        try:
            run(["nmcli", "connection", "up", uuid, "ifname", iface], timeout=60)
        except ShareError:
            if created:
                subprocess.run(
                    ["nmcli", "connection", "delete", uuid],
                    check=False,
                    capture_output=True,
                )
            elif saved:
                try:
                    self._restore_wifi(uuid, saved)
                except ShareError:
                    pass
            raise

    def _sync_dhcp6(self, iface, upstream, enabled, dns_v6=(), prefix="", host_first=0x100, host_last=0x1FF):
        try:
            if enabled:
                ensure_dhcp6(iface, upstream or "", dns_v6, prefix, host_first, host_last)
            else:
                stop_dhcp6()
        except ShareError as exc:
            _write_dhcp6_error(str(exc))

    def _sync_router(self, gateway, stay_awake):
        try:
            if gateway or stay_awake:
                ensure_router(gateway, stay_awake=stay_awake)
            else:
                stop_router()
        except ShareError as exc:
            _write_router_error(str(exc))

    def stop(self):
        bump_operation_epoch()
        abort_root_prompt()
        acquired = _operation_lock.acquire(timeout=3)
        try:
            self._stop_locked()
        finally:
            if acquired:
                _operation_lock.release()

    def _stop_locked(self):
        stop_helpers()
        state = load_state()
        if state and state.get("uuid"):
            self._stop_one(state)
        else:
            snap = self.snapshot()
            sharing = snap.get("sharing")
            if not sharing:
                return
            self._stop_one(
                {
                    "kind": "hotspot" if sharing.get("wifi_mode") == "ap" else "wired",
                    "uuid": sharing["uuid"],
                    "created": sharing.get("wifi_mode") == "ap",
                    "restore": None,
                    "source_restore": None,
                }
            )
        save_state(None)

    def _stop_one(self, state):
        uuid = state["uuid"]
        if state.get("created") or state.get("kind") == "hotspot":
            subprocess.run(["nmcli", "connection", "down", uuid], check=False, capture_output=True)
            run(["nmcli", "connection", "delete", uuid])
        else:
            restore = state.get("restore") or {
                "ipv4.method": "auto",
                "ipv4.addresses": "",
                "ipv6.method": "auto",
                "connection.autoconnect": "yes",
            }
            args = ["nmcli", "connection", "modify", uuid]
            for key, value in restore.items():
                args += [key, value if value is not None else ""]
            run(args)
            try:
                run(["nmcli", "connection", "up", uuid], timeout=12)
            except ShareError:
                # A WAN port often has no DHCP server once sharing is turned off.
                # The profile is already saved as a normal automatic connection.
                pass
        source = state.get("source_restore") or None
        if source:
            self._restore_source(source)

    def _restore_source(self, source):
        if not source or not source.get("uuid"):
            return
        metric = source.get("metric", "-1")
        run(["nmcli", "connection", "modify", source["uuid"], "ipv4.route-metric", metric or "-1"])
        if source.get("iface"):
            subprocess.run(
                ["nmcli", "device", "reapply", source["iface"]],
                check=False,
                capture_output=True,
            )

    def _check_choice(self, target, source, enable_ipv4, enable_ipv6, allow_same_radio=False):
        if not target:
            raise ShareError("Choose an adapter to share over.")
        if target == source and not allow_same_radio and not self._other_uplink(target):
            raise ShareError(
                "This Wi-Fi adapter is the computer's only internet connection. "
                "Use an Ethernet adapter as the LAN to keep it connected."
            )
        if not enable_ipv4 and not enable_ipv6:
            raise ShareError("Turn on IPv4 or IPv6.")

    def _other_uplink(self, iface):
        snap_default = _default_iface()
        if snap_default and snap_default != iface:
            return True
        text = run(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "device", "status"])
        for line in text.splitlines():
            parts = split_nmcli(line)
            if len(parts) < 3:
                continue
            device, kind, state = parts[0], parts[1], parts[2]
            if device != iface and kind in {"ethernet", "wifi"} and state.startswith("connected"):
                return True
        return False

    def _prefer_source(self, source, target):
        if not source or source == target or source == _default_iface():
            return None
        uuid = self._active_uuid(source)
        if not uuid:
            raise ShareError("Connect the internet source before sharing it.")
        fields = _connection_fields(uuid)
        previous = fields.get("ipv4.route-metric", "-1") or "-1"
        run(["nmcli", "connection", "modify", uuid, "ipv4.route-metric", "50"])
        subprocess.run(["nmcli", "device", "reapply", source], check=False, capture_output=True)
        return {"uuid": uuid, "iface": source, "metric": previous}

    def _prepare_ethernet(self, iface, enable_ipv4, enable_ipv6, address, ip_args):
        existing = self._ethernet_profile(iface)
        if existing:
            uuid = existing["uuid"]
            previous = {
                "ipv4.method": existing.get("ipv4.method") or "auto",
                "ipv4.addresses": _blank_nm(existing.get("ipv4.addresses")),
                "ipv4.dns": _blank_nm(existing.get("ipv4.dns")),
                "ipv4.shared-dhcp-range": _blank_nm(existing.get("ipv4.shared-dhcp-range")),
                "ipv6.method": existing.get("ipv6.method") or "auto",
                "ipv6.addresses": _blank_nm(existing.get("ipv6.addresses")),
                "ipv6.gateway": _blank_nm(existing.get("ipv6.gateway")),
                "ipv6.dns": _blank_nm(existing.get("ipv6.dns")),
                "ipv6.may-fail": existing.get("ipv6.may-fail") or "yes",
                "connection.autoconnect": existing.get("connection.autoconnect") or "yes",
            }
            created = False
        else:
            uuid = self._add_ethernet(iface, ip_args)
            return uuid, True, None
        args = [
            "nmcli",
            "connection",
            "modify",
            uuid,
            "connection.interface-name",
            iface,
            "connection.autoconnect",
            "yes",
            *ip_args,
        ]
        run(args)
        return uuid, created, previous

    def _add_ethernet(self, iface, ip_args):
        args = [
            "nmcli",
            "connection",
            "add",
            "type",
            "ethernet",
            "ifname",
            iface,
            "con-name",
            "Connectite",
            "connection.autoconnect",
            "yes",
            *ip_args,
        ]
        output = run(args)
        match = re.search(r"\(([0-9a-fA-F-]{36})\)", output)
        if match:
            return match.group(1)
        found = self._ethernet_profile(iface)
        if not found:
            raise ShareError("The Ethernet profile was created, but it could not be found.")
        return found["uuid"]

    def _ethernet_profile(self, iface):
        text = run(["nmcli", "-t", "-f", "NAME,UUID,TYPE,DEVICE", "connection", "show"])
        fallback = None
        for line in text.splitlines():
            parts = split_nmcli(line)
            if len(parts) < 4 or parts[2] != "802-3-ethernet":
                continue
            fields = _connection_fields(parts[1])
            bound = fields.get("connection.interface-name", "")
            if parts[3] == iface or bound == iface:
                fields["uuid"] = parts[1]
                return fields
            if parts[0] == "Connectite" and not bound:
                fields["uuid"] = parts[1]
                fallback = fields
        return fallback

    def _active_uuid(self, iface):
        text = run(["nmcli", "-t", "-f", "NAME,UUID,TYPE,DEVICE", "connection", "show", "--active"])
        for line in text.splitlines():
            parts = split_nmcli(line)
            if len(parts) >= 4 and parts[3] == iface:
                return parts[1]
        return ""

    def _add_hotspot(self, iface, ssid, enable_ipv4, enable_ipv6, address, radio, secret, ip_args):
        name = f"Connectite {ssid}"
        self._retire_named_ap(name)
        args = [
            "nmcli",
            "connection",
            "add",
            "type",
            "wifi",
            "ifname",
            iface,
            "con-name",
            name,
            "connection.autoconnect",
            "no",
            "ssid",
            ssid,
            "802-11-wireless.mode",
            "ap",
            *ip_args,
            *radio,
            *secret,
        ]
        return _uuid_from_add(run(args), "The hotspot profile was created, but it could not be found.")

    def _retire_named_ap(self, name):
        text = run(["nmcli", "-t", "-f", "NAME,UUID,TYPE,DEVICE", "connection", "show"])
        for line in text.splitlines():
            parts = split_nmcli(line)
            if len(parts) < 4 or parts[0] != name or parts[2] != "802-11-wireless":
                continue
            if parts[3] and parts[3] != "--":
                raise ShareError("A hotspot with that name is already running.")
            fields = _connection_fields(parts[1])
            if fields.get("802-11-wireless.mode") != "ap":
                continue
            run(["nmcli", "connection", "delete", parts[1]])

    def _add_wifi_client(self, iface, ssid, security, secret, band, number):
        args = [
            "nmcli",
            "connection",
            "add",
            "type",
            "wifi",
            "ifname",
            iface,
            "con-name",
            self._unused_connection_name(ssid),
            "connection.autoconnect",
            "yes",
            "ssid",
            ssid,
            "802-11-wireless.mode",
            "infrastructure",
            "ipv4.method",
            "auto",
            "ipv6.method",
            "auto",
        ]
        if band != "auto":
            args += ["802-11-wireless.band", band, "802-11-wireless.channel", str(number)]
        if security != "open":
            args += secret
        return _uuid_from_add(run(args), "The Wi-Fi profile was created, but it could not be found.")

    def _unused_connection_name(self, ssid):
        text = run(["nmcli", "-t", "-f", "NAME", "connection", "show"])
        used = {split_nmcli(line)[0] for line in text.splitlines() if split_nmcli(line)}
        if ssid not in used:
            return ssid
        for number in range(2, 30):
            candidate = f"{ssid} {number}"
            if candidate not in used:
                return candidate
        raise ShareError("A connection with that name already exists.")

    def _find_wifi_profile(self, iface, ssid):
        text = run(["nmcli", "-t", "-f", "NAME,UUID,TYPE,DEVICE", "connection", "show"])
        fallback = ""
        for line in text.splitlines():
            parts = split_nmcli(line)
            if len(parts) < 4 or parts[2] != "802-11-wireless":
                continue
            fields = _connection_fields(parts[1])
            mode = fields.get("802-11-wireless.mode", "") or "infrastructure"
            if mode != "infrastructure":
                continue
            if fields.get("802-11-wireless.ssid", "") != ssid:
                continue
            bound = fields.get("connection.interface-name", "")
            if bound and bound != iface:
                continue
            if parts[3] == iface:
                return parts[1]
            if not fallback:
                fallback = parts[1]
        return fallback

    def _apply_radio(self, uuid, band, number):
        if band == "auto" or not band:
            values = ["802-11-wireless.band", "", "802-11-wireless.channel", ""]
        else:
            values = ["802-11-wireless.band", band, "802-11-wireless.channel", ""]
            if number:
                values[-1] = str(number)
        run(["nmcli", "connection", "modify", uuid, *values])

    def _apply_security(self, uuid, security, secret):
        subprocess.run(
            ["nmcli", "connection", "modify", uuid, "remove", "802-11-wireless-security"],
            check=False,
            capture_output=True,
            text=True,
        )
        if security != "open" and secret:
            run(["nmcli", "connection", "modify", uuid, *secret])

    def _wifi_settings(self, uuid):
        fields = _connection_fields(uuid, secrets=True)
        saved = {}
        for key in WIFI_SETTING_KEYS:
            if key in fields and fields[key] not in {"", "--"}:
                saved[key] = fields[key]
        return saved

    def _restore_wifi(self, uuid, saved):
        band = saved.get("802-11-wireless.band", "")
        channel = saved.get("802-11-wireless.channel", "") or "0"
        if band in {"", "--"}:
            band = "auto"
        if channel in {"", "--", "0"}:
            number = 0
        else:
            number = int(channel)
        self._apply_radio(uuid, band, number)
        subprocess.run(
            ["nmcli", "connection", "modify", uuid, "remove", "802-11-wireless-security"],
            check=False,
            capture_output=True,
            text=True,
        )
        secret_args = []
        for key in WIFI_SECRET_KEYS:
            if key in saved:
                secret_args += [key, saved[key]]
        if secret_args:
            run(["nmcli", "connection", "modify", uuid, *secret_args])
        for key in ("connection.autoconnect", "802-11-wireless.mode"):
            if key in saved:
                run(["nmcli", "connection", "modify", uuid, key, saved[key]])


WIFI_SETTING_KEYS = (
    "802-11-wireless.band",
    "802-11-wireless.channel",
    "802-11-wireless.mode",
    "connection.autoconnect",
    "802-11-wireless-security.key-mgmt",
    "802-11-wireless-security.psk",
    "802-11-wireless-security.proto",
    "802-11-wireless-security.pairwise",
    "802-11-wireless-security.group",
    "802-11-wireless-security.pmf",
)
WIFI_SECRET_KEYS = (
    "802-11-wireless-security.key-mgmt",
    "802-11-wireless-security.psk",
    "802-11-wireless-security.proto",
    "802-11-wireless-security.pairwise",
    "802-11-wireless-security.group",
    "802-11-wireless-security.pmf",
)


def _uuid_from_add(output, missing):
    match = re.search(r"\(([0-9a-fA-F-]{36})\)", output)
    if not match:
        raise ShareError(missing)
    return match.group(1)


def _prefix(address_with_len):
    if not address_with_len or "/" not in address_with_len:
        return ""
    ip_text, length = address_with_len.split("/", 1)
    try:
        net = ipaddress.ip_interface(f"{ip_text}/{length}").network
    except ValueError:
        return address_with_len
    return str(net)


def apply_saved():
    settings = load_settings()
    backend = Backend()
    snap = backend.snapshot()
    if snap.get("sharing"):
        return
    target = settings.get("target") or ""
    mode, _, iface = target.partition(":")
    if not iface:
        raise ShareError("Open Connectite for Linux once and start sharing before using login start.")
    source = settings.get("source") or snap.get("default_iface") or ""
    if mode == "wifi":
        backend.start_hotspot(
            iface,
            source,
            settings.get("ssid") or "Connectite",
            settings.get("password") or "",
            bool(settings.get("ipv4", True)),
            bool(settings.get("ipv6", True)),
            settings.get("address") or "10.42.0.1/24",
            security=settings.get("security") or "wpa2",
            band=settings.get("band") or "auto",
            channel=settings.get("channel") or "0",
            dhcp_pool=settings.get("dhcp_pool") or "standard",
            dhcp_start=settings.get("dhcp_start") or "",
            dhcp_end=settings.get("dhcp_end") or "",
            dns_mode=settings.get("dns") or "auto",
            dns_custom=settings.get("dns_custom") or "",
            ipv6_mode=settings.get("ipv6_prefix") or "auto",
            ipv6_custom=settings.get("ipv6_address") or "",
            ipv6_pool=settings.get("ipv6_pool") or "standard",
            ipv6_start=settings.get("ipv6_start") or "",
            ipv6_end=settings.get("ipv6_end") or "",
            reservations=settings.get("reservations") or [],
            stay_awake=bool(settings.get("stay_awake", True)),
        )
    else:
        backend.start_wired(
            iface,
            source,
            bool(settings.get("ipv4", True)),
            bool(settings.get("ipv6", True)),
            settings.get("address") or "10.42.0.1/24",
            dhcp_pool=settings.get("dhcp_pool") or "standard",
            dhcp_start=settings.get("dhcp_start") or "",
            dhcp_end=settings.get("dhcp_end") or "",
            dns_mode=settings.get("dns") or "auto",
            dns_custom=settings.get("dns_custom") or "",
            ipv6_mode=settings.get("ipv6_prefix") or "auto",
            ipv6_custom=settings.get("ipv6_address") or "",
            ipv6_pool=settings.get("ipv6_pool") or "standard",
            ipv6_start=settings.get("ipv6_start") or "",
            ipv6_end=settings.get("ipv6_end") or "",
            reservations=settings.get("reservations") or [],
            stay_awake=bool(settings.get("stay_awake", True)),
        )


def _self_test():
    assert split_nmcli(r"a\:b:c:d") == ["a:b", "c", "d"]
    assert parse_share_address("10.42.0.1/24") == "10.42.0.1/24"
    assert dhcp_range("10.42.0.1/24") == "10.42.0.10 – 10.42.0.254"
    assert dhcp_bounds("10.42.0.1/24", "wide") == (
        ipaddress.IPv4Address("10.42.0.2"),
        ipaddress.IPv4Address("10.42.0.254"),
    )
    assert dhcp_bounds("10.42.0.1/24", "small") == (
        ipaddress.IPv4Address("10.42.0.10"),
        ipaddress.IPv4Address("10.42.0.29"),
    )
    assert dhcp_bounds("10.42.0.1/24", "custom", "10.42.0.20", "10.42.0.40") == (
        ipaddress.IPv4Address("10.42.0.20"),
        ipaddress.IPv4Address("10.42.0.40"),
    )
    try:
        dhcp_bounds("10.42.0.1/24", "custom", "10.42.0.1", "10.42.0.20")
    except ShareError:
        pass
    else:
        raise SystemExit("gateway was accepted in the DHCP range")
    try:
        dhcp_bounds("10.42.0.1/24", "custom", "10.42.0.0", "10.42.0.20")
    except ShareError:
        pass
    else:
        raise SystemExit("network address was accepted in the DHCP range")
    v4, v6 = dns_servers("cloudflare")
    assert v4 == ["1.1.1.1", "1.0.0.1"]
    assert v6[0].startswith("2606:")
    assert dns_servers("auto") == ([], [])
    assert dns_servers("custom", "9.9.9.9, 2620:fe::fe") == (["9.9.9.9"], ["2620:fe::fe"])
    try:
        dns_servers("custom", "resolver.example")
    except ShareError:
        pass
    else:
        raise SystemExit("a host name was accepted as DNS")
    preview = network_preview("192.168.137.1/24", "standard", "", "", "google", "")
    assert "192.168.137.1/24" in preview and "8.8.8.8" in preview
    assert "IPv6 prefix from the internet connection" in preview
    v6_only = network_preview(
        "not-an-address", "standard", "", "", "google", "", ipv4_on=False, ipv6_on=True
    )
    assert "IPv4" not in v6_only and "8.8.8.8" not in v6_only and "2001:4860:4860::8888" in v6_only
    v4_only = network_preview(
        "10.42.0.1/24", "standard", "", "", "google", "", ipv4_on=True, ipv6_on=False
    )
    assert v4_only.startswith("IPv4 gateway 10.42.0.1/24.") and "IPv6" not in v4_only
    assert "8.8.8.8" in v4_only and "2001:" not in v4_only
    assert network_preview("10.42.0.1/24", ipv4_on=False, ipv6_on=False) == ""
    assert parse_ipv6_prefix("fd42:4242:4242::/64") == "fd42:4242:4242::1/64"
    assert ipv6_choice("auto") == ""
    assert ipv6_pool_bounds("", "standard") == (0x100, 0x1FF)
    assert ipv6_pool_bounds("fd42:4242:4242::1/64", "wide") == (0x2, 0xFFFF)
    assert ipv6_pool_bounds("fd42:4242:4242::1/64", "small") == (0x100, 0x113)
    assert ipv6_pool_bounds("fd42:4242:4242::1/64", "custom", "::20", "::40") == (0x20, 0x40)
    try:
        ipv6_pool_bounds("fd42:4242:4242::1/64", "custom", "::1", "::20")
    except ShareError:
        pass
    else:
        raise SystemExit("IPv6 gateway was accepted in the DHCP range")
    try:
        parse_ipv6_prefix("fe80::1/64")
    except ShareError:
        pass
    else:
        raise SystemExit("link-local IPv6 prefix was accepted")
    assert wan_iface("none") == ""
    assert wan_iface("wlp3s0") == "wlp3s0"
    assert effective_ipv6_mode("auto", "none") == "fd42:4242:4242::1/64"
    assert effective_ipv6_mode("auto", "wlp3s0") == "auto"
    assert effective_ipv6_mode("fd00:10:42::1/64", "none") == "fd00:10:42::1/64"
    pinned = normalize_reservations(
        [{"mac": "02-11-22-33-44-55", "ip": "10.42.0.50", "name": "asus"}],
        "10.42.0.1/24",
    )
    assert pinned == [{"mac": "02:11:22:33:44:55", "ip": "10.42.0.50", "name": "asus"}]
    try:
        normalize_reservations([{"mac": "02:11:22:33:44:55", "ip": "10.42.0.1", "name": "gw"}], "10.42.0.1/24")
    except ShareError:
        pass
    else:
        raise SystemExit("the gateway was accepted as a pinned address")
    assert format_bytes(1500) == "1.5 KB"
    assert format_dns_choice([], []) == "This computer"
    assert format_dns_choice(["1.1.1.1", "1.0.0.1"], []) == "1.1.1.1, 1.0.0.1"
    ip_args, got_v4, got_v6, v6_prefix, host_first, host_last = share_ip_args(
        "10.42.0.1/24", "standard", "", "", "quad9", "", True, True
    )
    assert "10.42.0.10,10.42.0.254" in ip_args
    assert "ipv4.dns" not in ip_args
    assert "ipv6.dns" not in ip_args
    assert v6_prefix == "" and host_first == 0x100 and host_last == 0x1FF
    assert got_v4[0] == "9.9.9.9" and got_v6[0].startswith("2620:")
    fixed_args, _v4, _v6, fixed_prefix, _first, _last = share_ip_args(
        "10.42.0.1/24",
        "standard",
        "",
        "",
        "auto",
        "",
        True,
        True,
        "fd42:4242:4242::1/64",
    )
    assert fixed_prefix == "fd42:4242:4242::1/64"
    assert fixed_args[fixed_args.index("ipv6.addresses") + 1] == "fd42:4242:4242::1/64"
    try:
        parse_share_address("10.42.0.0/24")
    except ShareError:
        pass
    else:
        raise SystemExit("network address was accepted")
    neigh = parse_neigh(
        "10.42.0.221 lladdr 02:11:22:33:44:55 REACHABLE\n"
        "fe80::1 lladdr 02:11:22:33:44:55 STALE\n"
        "2001:db8::20 lladdr 02:11:22:33:44:55 STALE\n"
        "10.42.0.20 FAILED\n"
    )
    assert len(neigh) == 1
    assert neigh[0]["ipv4"] == "10.42.0.221"
    assert neigh[0]["ipv6"].startswith("2001:db8:")
    routes = "192.168.4.0/24 dev wlp3s0 proto kernel scope link src 192.168.4.229\n"
    assert address_overlaps("192.168.4.1/24", routes) == "192.168.4.0/24"
    assert address_overlaps("10.42.0.1/24", routes) == ""
    assert normalize_security("WPA3") == "wpa3"
    assert normalize_band("5 GHz") == "a"
    assert normalize_band("2.4 GHz") == "bg"
    assert normalize_band("automatic") == "auto"
    assert normalize_channel("auto", "36") == ("a", 36)
    assert normalize_channel("bg", "0") == ("bg", 0)
    assert security_args("open", "") == []
    owe = security_args("owe", "")
    assert owe[owe.index("802-11-wireless-security.key-mgmt") + 1] == "owe"
    assert owe[owe.index("802-11-wireless-security.pmf") + 1] == "3"
    wpa3 = security_args("wpa3", "correct-horse")
    assert wpa3[wpa3.index("802-11-wireless-security.key-mgmt") + 1] == "sae"
    assert wpa3[wpa3.index("802-11-wireless-security.pmf") + 1] == "3"
    wpa2 = security_args("wpa2", "correct-horse")
    assert wpa2[wpa2.index("802-11-wireless-security.proto") + 1] == "rsn"
    try:
        security_args("wpa2", "short")
    except ShareError:
        pass
    else:
        raise SystemExit("short password was accepted")
    try:
        normalize_channel("bg", 36)
    except ShareError:
        pass
    else:
        raise SystemExit("5 GHz channel was accepted on 2.4 GHz")
    assert band_args("a", 36) == [
        "802-11-wireless.band",
        "a",
        "802-11-wireless.channel",
        "36",
    ]
    assert band_args("bg", 0) == ["802-11-wireless.band", "bg"]
    assert band_args("auto", 0) == []
    assert describe_security("sae") == "WPA3 Personal"
    assert describe_security("owe") == "Enhanced Open"
    assert describe_security("") == "Open"
    assert describe_frequency("bg", 11) == "2.4 GHz, channel 11"
    assert describe_frequency("", 0) == "Automatic"
    assert android_phone_name("rndis_host", "18d1", "Google", "Pixel 8") == "Pixel 8"
    assert android_phone_name("cdc_ncm", "18d1", "Google", "Pixel 8") == "Pixel 8"
    assert android_phone_name("cdc_ncm", "04e8", "samsung", "SAMSUNG_Android") == "SAMSUNG"
    assert android_phone_name("rndis_host", "", "", "") == "Android phone"
    assert android_phone_name("cdc_ncm", "1234", "Android", "Android") == "Android phone"
    assert android_phone_name("cdc_ether", "0b95", "ASIX", "AX88179") == ""
    assert android_phone_name("cdc_ncm", "0bda", "Realtek", "USB 10/100 LAN") == ""
    assert android_phone_name("cdc_ether", "1111", "Acme", "USB Gigabit Ethernet") == ""
    assert android_phone_name("cdc_ncm", "1234", "Acme", "Dock") == ""
    assert android_phone_name("e1000e", "", "", "") == ""
    assert android_tether("not-a-real-iface") == ""
    assert (
        chipset_name(
            "Intel Corporation",
            "Wireless 7265 (Dual Band Wireless-AC 7265 [Stone Peak 2 AC])",
            "iwlwifi",
        )
        == "Intel Dual Band Wireless-AC 7265"
    )
    assert (
        chipset_name(
            "Realtek Semiconductor Co., Ltd.",
            "RTL8111/8168/8411 PCI Express Gigabit Ethernet Controller",
            "r8169",
        )
        == "Realtek RTL8111/8168/8411"
    )
    assert chipset_name("ASIX Electronics Corp.", "AX88179", "ax88179_178a") == "ASIX AX88179"
    assert chipset_name("", "", "unknown") == ""
    assert chipset_name("", "", "iwlwifi") == "iwlwifi"
    phone_root = Path(tempfile.mkdtemp(prefix="connectite-phone-"))
    try:
        iface_dir = phone_root / "class" / "net" / "usb0"
        interface = phone_root / "bus" / "1-1" / "1-1:1.0"
        interface.mkdir(parents=True)
        iface_dir.mkdir(parents=True)
        (iface_dir / "device").symlink_to(interface)
        driver = phone_root / "bus" / "drivers" / "rndis_host"
        driver.mkdir(parents=True)
        (interface / "driver").symlink_to(driver)
        usb = interface.parent
        (usb / "idVendor").write_text("18d1\n")
        (usb / "manufacturer").write_text("Google\n")
        (usb / "product").write_text("Pixel 8\n")
        assert android_tether("usb0", phone_root) == "Pixel 8"
        nic = phone_root / "class" / "net" / "enx1"
        nic_if = phone_root / "bus" / "2-1" / "2-1:1.0"
        nic_if.mkdir(parents=True)
        nic.mkdir(parents=True)
        (nic / "device").symlink_to(nic_if)
        nic_driver = phone_root / "bus" / "drivers" / "cdc_ncm"
        nic_driver.mkdir(parents=True)
        (nic_if / "driver").symlink_to(nic_driver)
        (nic_if.parent / "idVendor").write_text("0bda\n")
        (nic_if.parent / "manufacturer").write_text("Realtek\n")
        (nic_if.parent / "product").write_text("USB 10/100 LAN\n")
        assert android_tether("enx1", phone_root) == ""
    finally:
        shutil.rmtree(phone_root)
    assert _security_label({"type": "ethernet"}, {}) == ""
    assert _frequency_label({"type": "wifi", "freq": "5 GHz"}, {}) == "5 GHz"
    assert _tool("iw").endswith("/iw") or _tool("iw") == "iw"
    assert _band_name("5805.0") == "5 GHz"
    assert _band_name("2412") == "2.4 GHz"
    assert _band_name("6115") == "6 GHz"
    assert _band_name("") == ""
    before = operation_epoch()
    bump_operation_epoch()
    assert operation_epoch() == before + 1
    sleeper = subprocess.Popen(["sleep", "30"], start_new_session=True)
    global _root_proc
    with _root_proc_lock:
        _root_proc = sleeper
    abort_root_prompt()
    sleeper.wait(timeout=3)
    assert sleeper.poll() is not None
    with _root_proc_lock:
        if _root_proc is sleeper:
            _root_proc = None
    import ipv6dhcp

    ipv6dhcp.self_test()
    print("ok")


if __name__ == "__main__":
    _self_test()

