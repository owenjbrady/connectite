#!/usr/bin/env python3
"""Serves IPv6 DHCP, the status page, and stay-awake.

NetworkManager announces an IPv6 prefix and serves IPv4 DHCP. It does not
answer DHCPv6. This program assigns addresses on the LAN prefix and
delegates the other prefixes upstream gave this computer, then routes each
delegated prefix to the router that asked for it. It listens on UDP 547.

It also writes the DHCP options NetworkManager's dnsmasq reads: DNS, pinned
addresses, and names such as connectite.lan.

The same program serves the status page on port 53902 (with automatic fallback),
bound to the LAN address, and holds stay-awake so closing the window leaves
the router running. It has to run as root.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import ipaddress
import json
import os
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

SOLICIT = 1
ADVERTISE = 2
REQUEST = 3
CONFIRM = 4
RENEW = 5
REBIND = 6
REPLY = 7
RELEASE = 8
DECLINE = 9
INFORMATION_REQUEST = 11

CLIENTID = 1
SERVERID = 2
IA_NA = 3
IAADDR = 5
ORO = 6
PREFERENCE = 7
STATUS = 13
RAPID_COMMIT = 14
DNS_SERVERS = 23
IA_PD = 25
IAPREFIX = 26
CLIENT_LINKLAYER = 79

SUCCESS = 0
NOADDRS = 2
NOBINDING = 3
NOTONLINK = 4
NOPREFIX = 6

HOST_FIRST = 0x100
HOST_LAST = 0x1FF
PREFIX_LIMIT = 16
STATUS_CODE = {
    SUCCESS: "success",
    NOADDRS: "no addresses",
    NOBINDING: "no binding",
    NOTONLINK: "not on link",
    NOPREFIX: "no prefix",
}

RUN_DIR = Path("/run/connectite")
PID_PATH = RUN_DIR / "ipv6-dhcp.pid"
STATUS_PATH = RUN_DIR / "ipv6-dhcp.json"
ROUTER_PID = RUN_DIR / "router.pid"
ROUTER_LOCK = RUN_DIR / "router.lock"
ROUTER_STATUS = RUN_DIR / "router.json"
ROUTER_LOG = RUN_DIR / "router.log"
LEASE_PATH = Path("/var/lib/connectite/dhcp6.json")
LOG_PATH = RUN_DIR / "dhcp6.log"
LIBEXEC = Path("/usr/local/libexec/connectite-ipv6-dhcp")
POLICY_DEST = Path("/usr/share/polkit-1/actions/com.owenbrady.connectite.policy")
CLIENT_DNS_FILE = Path("/etc/NetworkManager/dnsmasq-shared.d/connectite.conf")
STATUS_HTTP_PORTS = (53902, 53903, 53904, 0)

IFACE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,15}$")
ADDR_RE = re.compile(
    r"inet6 ([0-9a-f:]+)/(\d+) scope (\S+)(?:.*?)valid_lft (\S+) preferred_lft (\S+)"
)


def check_iface(name):
    if not name or not IFACE_RE.match(name):
        raise ValueError("invalid interface")
    if name == "lo" or not (Path("/sys/class/net") / name).exists():
        raise ValueError("invalid interface")
    return name


def opt(code, payload):
    return struct.pack("!HH", code, len(payload)) + payload


def parse_options(data):
    found = []
    index = 0
    while index + 4 <= len(data):
        code, length = struct.unpack_from("!HH", data, index)
        index += 4
        if index + length > len(data):
            break
        found.append((code, data[index : index + length]))
        index += length
    return found


def option(options, code):
    for item_code, payload in options:
        if item_code == code:
            return payload
    return None


def duid_mac(duid):
    if len(duid) >= 8 and duid[0:2] == b"\x00\x03" and duid[2:4] == b"\x00\x01":
        return duid[4:10]
    if len(duid) >= 14 and duid[0:2] == b"\x00\x01" and duid[2:4] == b"\x00\x01":
        return duid[8:14]
    return b""


def mac_text(raw):
    if len(raw) != 6:
        return ""
    return ":".join(f"{byte:02x}" for byte in raw)


def mac_from_packet(options, duid):
    link = option(options, CLIENT_LINKLAYER)
    if link and len(link) >= 8 and link[0:2] == b"\x00\x01":
        return mac_text(link[2:8])
    return mac_text(duid_mac(duid))


def server_duid(mac):
    parts = [int(piece, 16) for piece in mac.split(":")]
    if len(parts) != 6:
        raise ValueError("invalid mac")
    return struct.pack("!HH", 3, 1) + bytes(parts)


def lifetime_seconds(text):
    if text == "forever":
        return 7200
    digits = text[:-3] if text.endswith("sec") else text
    try:
        value = int(digits)
    except ValueError:
        return 0
    if value < 0:
        return 0
    return min(value, 7200)


def spare_prefixes(delegated, onlink, limit=PREFIX_LIMIT):
    """Prefixes this computer may hand to a router on the shared link."""
    onlink_nets = [ipaddress.ip_network(net, strict=False) for net in onlink]
    result = []
    for block in delegated:
        block = ipaddress.ip_network(block, strict=False)
        if block.prefixlen > 64:
            continue
        if block.prefixlen == 64:
            if any(block.overlaps(net) for net in onlink_nets):
                continue
            result.append((block, block))
            continue
        count = 0
        for sub in block.subnets(new_prefix=64):
            if any(sub.overlaps(net) for net in onlink_nets):
                continue
            result.append((block, sub))
            count += 1
            if count >= limit:
                break
    return result


def contiguous(networks):
    ordered = sorted(networks, key=lambda net: int(net.network_address))
    if len(ordered) < 2:
        return True
    step = 1 << (128 - ordered[0].prefixlen)
    for first, second in zip(ordered, ordered[1:]):
        if first.prefixlen != second.prefixlen:
            return False
        if int(second.network_address) != int(first.network_address) + step:
            return False
    return True


def format_prefixes(networks):
    if not networks:
        return ""
    parts = []
    for want_global in (True, False):
        group = [net for net in networks if net.is_global is want_global]
        if not group:
            continue
        group = sorted(group, key=lambda net: int(net.network_address))
        if len(group) == 1:
            parts.append(str(group[0]))
        elif contiguous(group):
            parts.append(f"{group[0]} – {group[-1]}")
        else:
            parts.append(f"{len(group)} prefixes from {group[0]}")
    return ", ".join(parts)


def format_address_range(network, first=HOST_FIRST, last=HOST_LAST):
    if network is None:
        return ""
    base = int(network.network_address)
    start = ipaddress.IPv6Address(base + first)
    end = ipaddress.IPv6Address(base + last)
    return f"{start} – {end}"


def build_ra(prefix, preferred, valid, dns, router_lifetime):
    flags = 0xC0  # managed and other-config, so clients also use DHCP
    packet = struct.pack("!BBHBBHII", 134, 0, 0, 64, flags, router_lifetime, 0, 0)
    prefix_bytes = socket.inet_pton(socket.AF_INET6, str(prefix.network_address))
    # L and A set: on-link, and SLAAC still works beside DHCP.
    packet += struct.pack("!BBBBII4s16s", 3, 4, prefix.prefixlen, 0xC0, valid, preferred, b"\0\0\0\0", prefix_bytes)
    if dns:
        packed = b"".join(socket.inet_pton(socket.AF_INET6, str(addr)) for addr in dns)
        length = 1 + 2 * len(dns)
        packet += struct.pack("!BBHI", 25, length, 0, valid) + packed
    return packet


def _status_option(code):
    text = STATUS_CODE.get(code, "").encode()
    return opt(STATUS, struct.pack("!H", code) + text)


def _ia_container(code, iaid, t1, t2, nested):
    return opt(code, struct.pack("!III", iaid, t1, t2) + nested)


def _times(preferred, valid):
    preferred = max(0, min(int(preferred), int(valid)))
    valid = max(preferred, int(valid))
    if preferred <= 1:
        return 0, 0, preferred, valid
    t1 = max(1, preferred // 2)
    t2 = max(t1, min(valid, preferred * 4 // 5))
    return t1, t2, preferred, valid


class Engine:
    """Assign IPv6 addresses and prefixes. It does not touch the network."""

    def __init__(self, server_id):
        self.server_id = server_id
        self.network = None
        self.preferred = 0
        self.valid = 0
        self.reserved = set()
        self.pool = []
        self.dns = []
        self.na = {}
        self.pd = {}
        self.host_first = HOST_FIRST
        self.host_last = HOST_LAST

    def configure(self, network, preferred, valid, pool, reserved, dns, host_first=HOST_FIRST, host_last=HOST_LAST):
        self.network = network
        self.preferred = preferred
        self.valid = valid
        self.pool = list(pool)
        self.reserved = set(reserved)
        self.dns = list(dns)
        self.host_first = int(host_first)
        self.host_last = int(host_last)

    def lease_views(self):
        now = time.time()
        rows = []
        seen = set()
        for (duid, _iaid), lease in self.na.items():
            if lease["expires"] <= now:
                continue
            key = duid
            row = seen_row(seen, key)
            row["mac"] = lease.get("mac") or ""
            row["ipv6"] = str(lease["address"])
            row["link_local"] = lease.get("link_local") or ""
            if key not in seen:
                rows.append(row)
                seen.add(key)
        for (duid, _iaid, _parent), lease in self.pd.items():
            if lease["expires"] <= now:
                continue
            key = duid
            if key in seen:
                row = next(item for item in rows if item["duid"] == duid.hex())
            else:
                row = seen_row(seen, key)
                row["mac"] = lease.get("mac") or ""
                row["link_local"] = lease.get("link_local") or ""
                rows.append(row)
                seen.add(key)
            prefixes = row.setdefault("prefixes", [])
            text = str(lease["prefix"])
            if text not in prefixes:
                prefixes.append(text)
            if not row.get("mac"):
                row["mac"] = lease.get("mac") or ""
            if not row.get("link_local"):
                row["link_local"] = lease.get("link_local") or ""
        for row in rows:
            row.pop("duid", None)
        return rows

    def routes(self):
        now = time.time()
        found = []
        for lease in self.pd.values():
            if lease["expires"] <= now or not lease.get("link_local"):
                continue
            found.append((lease["prefix"], lease["link_local"]))
        return found

    def drop_unavailable(self, now=None):
        now = time.time() if now is None else now
        available = {sub for _parent, sub in self.pool}
        dropped = []
        for key, lease in list(self.pd.items()):
            if lease["expires"] <= now or lease["prefix"] not in available:
                dropped.append(lease)
                del self.pd[key]
        if self.network is None:
            self.na.clear()
            return dropped
        for key, lease in list(self.na.items()):
            if lease["expires"] <= now or not _in_network(lease["address"], self.network):
                del self.na[key]
        return dropped

    def handle(self, data, link_local, mac=""):
        if len(data) < 4:
            return None
        msg_type = data[0]
        if msg_type not in {SOLICIT, REQUEST, CONFIRM, RENEW, REBIND, RELEASE, DECLINE, INFORMATION_REQUEST}:
            return None
        xid = data[1:4]
        options = parse_options(data[4:])
        client = option(options, CLIENTID)
        if client is None and msg_type != INFORMATION_REQUEST:
            return None
        server = option(options, SERVERID)
        if server is not None and server != self.server_id and msg_type in {REQUEST, RENEW, RELEASE, DECLINE}:
            return None
        if mac == "" and client:
            mac = mac_from_packet(options, client)
        rapid = option(options, RAPID_COMMIT) is not None
        reply_type = REPLY if msg_type != SOLICIT or rapid else ADVERTISE
        body = b""
        if client:
            body += opt(CLIENTID, client)
        body += opt(SERVERID, self.server_id)
        if reply_type == ADVERTISE:
            body += opt(PREFERENCE, bytes([255]))
        if rapid and msg_type == SOLICIT:
            body += opt(RAPID_COMMIT, b"")
        if self.dns:
            packed = b"".join(socket.inet_pton(socket.AF_INET6, str(addr)) for addr in self.dns[:4])
            if packed:
                body += opt(DNS_SERVERS, packed)
        if msg_type == INFORMATION_REQUEST:
            return bytes([REPLY]) + xid + body

        for code, payload in options:
            if code == IA_NA:
                body += self._ia_na(msg_type, client, payload, link_local, mac)
            elif code == IA_PD:
                body += self._ia_pd(msg_type, client, payload, link_local, mac)
        return bytes([reply_type]) + xid + body

    def _ia_na(self, msg_type, client, payload, link_local, mac):
        parsed = _parse_ia(payload)
        if parsed is None:
            return b""
        iaid, _t1, _t2, inner = parsed
        key = (client, iaid)
        now = time.time()
        if msg_type in {RELEASE, DECLINE}:
            self.na.pop(key, None)
            return _ia_container(IA_NA, iaid, 0, 0, _status_option(SUCCESS))
        wanted = _ia_addresses(inner)
        if self.network is None or self.valid <= 0:
            return _ia_container(IA_NA, iaid, 0, 0, _status_option(NOADDRS))
        if msg_type == CONFIRM:
            if wanted and all(_in_network(addr, self.network) for addr in wanted):
                return _ia_container(IA_NA, iaid, 0, 0, _status_option(SUCCESS))
            return _ia_container(IA_NA, iaid, 0, 0, _status_option(NOTONLINK))
        current = self.na.get(key)
        address = None
        if wanted:
            for candidate in wanted:
                if _in_network(candidate, self.network) and self._na_free(candidate, key):
                    address = candidate
                    break
        if address is None and current and current["expires"] > now and self._na_free(current["address"], key):
            address = current["address"]
        if address is None and msg_type in {RENEW, REBIND}:
            return _ia_container(IA_NA, iaid, 0, 0, _status_option(NOBINDING))
        if address is None:
            address = self._pick_address(client, iaid)
        if address is None:
            return _ia_container(IA_NA, iaid, 0, 0, _status_option(NOADDRS))
        t1, t2, preferred, valid = _times(self.preferred, self.valid)
        self.na[key] = {
            "address": address,
            "expires": now + max(valid, 1),
            "mac": mac,
            "link_local": link_local,
        }
        raw = socket.inet_pton(socket.AF_INET6, str(address))
        nested = opt(IAADDR, raw + struct.pack("!II", preferred, valid))
        return _ia_container(IA_NA, iaid, t1, t2, nested)

    def _ia_pd(self, msg_type, client, payload, link_local, mac):
        parsed = _parse_ia(payload)
        if parsed is None:
            return b""
        iaid, _t1, _t2, inner = parsed
        now = time.time()
        owned = [key for key in self.pd if key[0] == client and key[1] == iaid]
        if msg_type in {RELEASE, DECLINE}:
            for key in owned:
                del self.pd[key]
            return _ia_container(IA_PD, iaid, 0, 0, _status_option(SUCCESS))
        if not self.pool or self.valid <= 0:
            return _ia_container(IA_PD, iaid, 0, 0, _status_option(NOPREFIX))
        hints = _prefix_hints(inner)
        chosen = {}
        for parent, sub in self.pool:
            parent_key = str(parent)
            if parent_key in chosen:
                continue
            hinted = _hint_match(hints, parent, sub)
            if hinted is not None:
                holder = self._pd_holder(sub)
                if holder is None or holder == (client, iaid):
                    chosen[parent_key] = sub
        for parent, sub in self.pool:
            parent_key = str(parent)
            if parent_key in chosen:
                continue
            existing = self.pd.get((client, iaid, parent_key))
            if existing and existing["prefix"] == sub and existing["expires"] > now:
                chosen[parent_key] = sub
                continue
            if self._pd_holder(sub) is None and parent_key not in chosen:
                chosen[parent_key] = sub
        if not chosen and msg_type in {RENEW, REBIND}:
            return _ia_container(IA_PD, iaid, 0, 0, _status_option(NOBINDING))
        if not chosen:
            return _ia_container(IA_PD, iaid, 0, 0, _status_option(NOPREFIX))
        for key in owned:
            if key[2] not in chosen:
                del self.pd[key]
        t1, t2, preferred, valid = _times(self.preferred, self.valid)
        nested = b""
        for parent_key, sub in chosen.items():
            self.pd[(client, iaid, parent_key)] = {
                "prefix": sub,
                "expires": now + max(valid, 1),
                "mac": mac,
                "link_local": link_local,
            }
            raw = socket.inet_pton(socket.AF_INET6, str(sub.network_address))
            nested += opt(IAPREFIX, struct.pack("!IIB", preferred, valid, sub.prefixlen) + raw)
        return _ia_container(IA_PD, iaid, t1, t2, nested)

    def _in_pool(self, address):
        if self.network is None or not _in_network(address, self.network):
            return False
        host = int(address) - int(self.network.network_address)
        return self.host_first <= host <= self.host_last

    def _na_free(self, address, key):
        if address in self.reserved or not self._in_pool(address):
            return False
        now = time.time()
        for other, lease in self.na.items():
            if other != key and lease["address"] == address and lease["expires"] > now:
                return False
        return True

    def _pd_holder(self, prefix):
        now = time.time()
        for (duid, iaid, _parent), lease in self.pd.items():
            if lease["prefix"] == prefix and lease["expires"] > now:
                return duid, iaid
        return None

    def _pick_address(self, duid, iaid):
        span = self.host_last - self.host_first + 1
        if span <= 0:
            return None
        digest = hashlib.sha256(duid + struct.pack("!I", iaid)).digest()
        offset = int.from_bytes(digest[:4], "big") % span
        base = int(self.network.network_address)
        for step in range(span):
            host = self.host_first + (offset + step) % span
            address = ipaddress.IPv6Address(base + host)
            if self._na_free(address, (duid, iaid)):
                return address
        return None


def seen_row(seen, duid):
    return {"duid": duid.hex(), "mac": "", "ipv6": "", "link_local": "", "prefixes": []}


def _parse_ia(payload):
    if len(payload) < 12:
        return None
    iaid, t1, t2 = struct.unpack_from("!III", payload, 0)
    return iaid, t1, t2, parse_options(payload[12:])


def _ia_addresses(options):
    found = []
    for code, payload in options:
        if code == IAADDR and len(payload) >= 16:
            found.append(ipaddress.IPv6Address(payload[:16]))
    return found


def _prefix_hints(options):
    hints = []
    for code, payload in options:
        if code != IAPREFIX or len(payload) < 25:
            continue
        _preferred, _valid, plen = struct.unpack_from("!IIB", payload, 0)
        address = ipaddress.IPv6Address(payload[9:25])
        if int(address) == 0:
            hints.append(plen)
            continue
        try:
            hints.append(ipaddress.ip_network((address, plen), strict=False))
        except ValueError:
            continue
    return hints


def _hint_match(hints, parent, sub):
    for hint in hints:
        if isinstance(hint, int):
            if hint == sub.prefixlen:
                return sub
            continue
        if hint == sub or (hint.prefixlen == sub.prefixlen and hint.network_address == sub.network_address):
            return sub
        if hint.subnet_of(parent) and hint.prefixlen == 64 and hint == sub:
            return sub
    return None


def _in_network(address, network):
    try:
        return address in network
    except TypeError:
        return False


def _tool(name):
    found = shutil.which(name)
    if found:
        return found
    for folder in ("/usr/sbin", "/sbin", "/usr/bin", "/bin"):
        candidate = Path(folder) / name
        if os.access(candidate, os.X_OK):
            return str(candidate)
    return name


def read_onlink(iface):
    done = subprocess.run(
        [_tool("ip"), "-6", "-o", "addr", "show", "dev", iface, "scope", "global"],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        return None
    rows = []
    for line in done.stdout.splitlines():
        match = ADDR_RE.search(line)
        if not match:
            continue
        address = ipaddress.ip_interface(f"{match.group(1)}/{match.group(2)}")
        if address.network.prefixlen != 64:
            continue
        valid = lifetime_seconds(match.group(4))
        preferred = min(lifetime_seconds(match.group(5)), valid)
        deprecated = "deprecated" in line
        rows.append(
            {
                "address": address.ip,
                "network": address.network,
                "valid": valid,
                "preferred": preferred,
                "deprecated": deprecated,
            }
        )
    rows.sort(key=lambda row: (row["deprecated"], not row["network"].is_global))
    return rows


def read_link_local(iface):
    text = subprocess.run(
        [_tool("ip"), "-6", "-o", "addr", "show", "dev", iface, "scope", "link"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    for line in text.splitlines():
        match = ADDR_RE.search(line)
        if match:
            return str(ipaddress.IPv6Address(match.group(1)))
    return ""


def read_delegated(skip_iface):
    prefixes = []
    dns = []
    devices = []
    link = subprocess.run([_tool("ip"), "-o", "link", "show"], capture_output=True, text=True, check=False)
    if link.returncode != 0:
        return None
    link = link.stdout
    for line in link.splitlines():
        parts = line.split(":", 2)
        if len(parts) < 2:
            continue
        name = parts[1].strip().split("@", 1)[0]
        if name and name != "lo":
            devices.append(name)
    if skip_iface in devices:
        devices.remove(skip_iface)
        devices.append(skip_iface)
    for device in devices:
        if device == skip_iface:
            continue
        shown = subprocess.run(
            ["nmcli", "-f", "DHCP6,IP6.DNS", "device", "show", device],
            capture_output=True,
            text=True,
            check=False,
        ).stdout
        for line in shown.splitlines():
            if "ip6_prefix" in line and "=" in line:
                for token in line.split("=", 1)[1].split():
                    try:
                        prefixes.append(ipaddress.ip_network(token, strict=False))
                    except ValueError:
                        continue
            if "dhcp6_name_servers" in line or line.strip().startswith("IP6.DNS"):
                chunk = line.split("=", 1)[-1] if "=" in line else line.split(":", 1)[-1]
                for token in chunk.replace(",", " ").split():
                    try:
                        addr = ipaddress.IPv6Address(token)
                    except ValueError:
                        continue
                    if addr.is_link_local or addr.is_multicast or addr.is_loopback:
                        continue
                    if addr not in dns:
                        dns.append(addr)
    return prefixes, dns


def shared_still(iface):
    shown = subprocess.run(
        ["nmcli", "-t", "-f", "GENERAL.CONNECTION", "device", "show", iface],
        capture_output=True,
        text=True,
        check=False,
    )
    if shown.returncode != 0:
        return None
    name = ""
    for line in shown.stdout.splitlines():
        if ":" in line:
            name = line.split(":", 1)[1].replace("\\:", ":").strip()
    if not name or name == "--":
        return False
    methods = subprocess.run(
        ["nmcli", "-g", "ipv6.method", "connection", "show", name],
        capture_output=True,
        text=True,
        check=False,
    )
    if methods.returncode != 0:
        return None
    return methods.stdout.strip() == "shared"


def client_dns_config(addresses):
    """dnsmasq lines that hand the chosen IPv4 DNS servers to shared clients."""
    servers = []
    for item in addresses:
        try:
            parsed = ipaddress.ip_address(str(item).strip())
        except ValueError as exc:
            raise ValueError("DNS address is not usable.") from exc
        if parsed.version == 4 and str(parsed) not in servers:
            servers.append(str(parsed))
    if not servers:
        return ""
    lines = ["dhcp-option=option:dns-server," + ",".join(servers)]
    lines.extend(f"server={addr}" for addr in servers)
    return "\n".join(lines) + "\n"


def lan_dhcp_config(addresses, hosts, gateway):
    """dnsmasq lines for DNS, pinned devices, and LAN names."""
    lines = []
    base = client_dns_config(addresses)
    if base:
        lines.extend(base.rstrip("\n").splitlines())
    gateway = str(gateway or "").strip()
    if gateway:
        parsed = ipaddress.IPv4Address(gateway)
        lines.append("domain=lan")
        lines.append(f"address=/connectite.lan/{parsed}")
        lines.append(f"dhcp-option=option:ntp-server,{parsed}")
    for mac, ip, name in hosts:
        mac = str(mac).strip().lower()
        ip = str(ipaddress.IPv4Address(str(ip).strip()))
        name = str(name or "").strip().lower()
        if not re.fullmatch(r"([0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
            raise ValueError("Pinned device MAC is not usable.")
        row = f"dhcp-host={mac},{ip}"
        if name:
            if not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?", name):
                raise ValueError("Pinned device name is not usable.")
            row += f",{name}"
            lines.append(f"address=/{name}.lan/{ip}")
        lines.append(row)
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def write_lan_dhcp(addresses, hosts, gateway):
    if os.geteuid() != 0:
        raise SystemExit("LAN DHCP settings need root.")
    text = lan_dhcp_config(addresses, hosts, gateway)
    CLIENT_DNS_FILE.parent.mkdir(parents=True, exist_ok=True)
    if not text:
        CLIENT_DNS_FILE.unlink(missing_ok=True)
        return
    temporary = CLIENT_DNS_FILE.with_suffix(".tmp")
    temporary.write_text(text)
    os.chmod(temporary, 0o644)
    os.chown(temporary, 0, 0)
    os.replace(temporary, CLIENT_DNS_FILE)


def install_system_files():
    if os.geteuid() != 0:
        raise SystemExit("IPv6 DHCP installation needs root.")
    source = Path(__file__).resolve()
    policy = source.with_name("com.owenbrady.connectite.policy")
    LIBEXEC.parent.mkdir(parents=True, exist_ok=True)
    data = source.read_bytes()
    temporary = LIBEXEC.with_suffix(".tmp")
    temporary.write_bytes(data)
    os.chmod(temporary, 0o755)
    os.chown(temporary, 0, 0)
    os.replace(temporary, LIBEXEC)
    if policy.is_file():
        POLICY_DEST.parent.mkdir(parents=True, exist_ok=True)
        policy_tmp = POLICY_DEST.with_suffix(".tmp")
        policy_tmp.write_bytes(policy.read_bytes())
        os.chmod(policy_tmp, 0o644)
        os.chown(policy_tmp, 0, 0)
        os.replace(policy_tmp, POLICY_DEST)


def _cmdline_matches(pid):
    try:
        command = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode()
    except OSError:
        return False
    return "ipv6dhcp.py" in command or "connectite-ipv6-dhcp" in command


def stop_running():
    try:
        pid = int(PID_PATH.read_text().strip())
    except (OSError, ValueError):
        return 0
    if not _cmdline_matches(pid):
        return 0
    os.kill(pid, signal.SIGTERM)
    for _ in range(30):
        try:
            os.kill(pid, 0)
        except OSError:
            return 0
        time.sleep(0.1)
    os.kill(pid, signal.SIGKILL)
    return 0


class Service:
    def __init__(self, iface, upstream, foreground=False, dns=None, prefix="", host_first=HOST_FIRST, host_last=HOST_LAST):
        self.iface = iface
        self.upstream = upstream
        self.foreground = foreground
        self.fixed_prefix = ipaddress.ip_network(prefix, strict=False) if prefix else None
        self.host_first = int(host_first)
        self.host_last = int(host_last)
        self.fixed_dns = []
        for item in dns or []:
            parsed = ipaddress.ip_address(str(item))
            if parsed.version == 6:
                self.fixed_dns.append(parsed)
        self.stop = False
        self.sock = None
        self.ra_sock = None
        self.engine = None
        self.routes = set()
        self.misses = 0
        self.log = None
        self.lock = None
        self._onlink = None
        self._pool = []
        self._last_onlink = []
        self._last_delegated = []
        self._last_dns = []
        self._onlink_miss = 0

    def serve(self):
        if os.geteuid() != 0:
            raise SystemExit("IPv6 DHCP has to run as root.")
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        LEASE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self._lock()
        self._open_log()
        self._prepare_engine()
        self._bind()
        if not self.foreground:
            self._detach()
        self._write_pid()
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)
        self._load_leases()
        self._refresh(force_routes=True)
        self._log(f"listening on {self.iface}")
        try:
            while not self.stop:
                self._refresh()
                if self._sharing_gone():
                    break
                readable, _w, _e = select.select([self.sock], [], [], 2)
                if self.stop:
                    break
                if not readable:
                    self._send_ra()
                    continue
                data, src = self.sock.recvfrom(8192)
                self._on_packet(data, src)
        finally:
            self._shutdown()

    def _on_signal(self, _signum, _frame):
        self.stop = True

    def _lock(self):
        PID_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.lock = PID_PATH.open("a+")
        import fcntl

        try:
            fcntl.flock(self.lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.seek(0)
            text = self.lock.read().strip()
            raise SystemExit(0 if text else 1)

    def _open_log(self):
        self.log = LOG_PATH.open("a", encoding="utf-8")
        if not self.foreground:
            return
        # Foreground keeps the terminal; the file still gets a copy.

    def _log(self, message):
        line = time.strftime("%Y-%m-%d %H:%M:%S") + " " + message
        if self.log:
            self.log.write(line + "\n")
            self.log.flush()
        if self.foreground:
            print(line, file=sys.stderr)

    def _prepare_engine(self):
        mac = (Path("/sys/class/net") / self.iface / "address").read_text().strip()
        self.engine = Engine(server_duid(mac))

    def _bind(self):
        ifindex = socket.if_nametoindex(self.iface)
        sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, self.iface.encode() + b"\0")
        sock.bind(("::", 547))
        group = socket.inet_pton(socket.AF_INET6, "ff02::1:2") + struct.pack("I", ifindex)
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_JOIN_GROUP, group)
        self.sock = sock
        ra = socket.socket(socket.AF_INET6, socket.SOCK_RAW, socket.IPPROTO_ICMPV6)
        ra.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, 255)
        ra.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_UNICAST_HOPS, 255)
        ra.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, self.iface.encode() + b"\0")
        self.ra_sock = ra
        self.ifindex = ifindex

    def _detach(self):
        read_end, write_end = os.pipe()
        pid = os.fork()
        if pid > 0:
            os.close(write_end)
            status = os.read(read_end, 1)
            os._exit(0 if status == b"1" else 1)
        os.close(read_end)
        os.setsid()
        self._ready = write_end

    def _write_pid(self):
        PID_PATH.write_text(str(os.getpid()) + "\n")
        os.chmod(PID_PATH, 0o644)
        if getattr(self, "_ready", None):
            os.write(self._ready, b"1")
            os.close(self._ready)
            self._ready = None
        null = os.open(os.devnull, os.O_RDONLY)
        os.dup2(null, 0)
        os.close(null)
        if not self.foreground:
            null = os.open(os.devnull, os.O_RDONLY)
            os.dup2(null, 0)
            os.close(null)
        if not self.foreground and self.log:
            os.dup2(self.log.fileno(), 1)
            os.dup2(self.log.fileno(), 2)

    def _load_leases(self):
        try:
            saved = json.loads(LEASE_PATH.read_text())
        except (OSError, json.JSONDecodeError):
            return
        now = time.time()
        for row in saved.get("na", []):
            if row.get("expires", 0) <= now:
                continue
            try:
                duid = bytes.fromhex(row["duid"])
                address = ipaddress.IPv6Address(row["address"])
            except (KeyError, ValueError):
                continue
            self.engine.na[(duid, int(row["iaid"]))] = {
                "address": address,
                "expires": row["expires"],
                "mac": row.get("mac") or "",
                "link_local": row.get("link_local") or "",
            }
        for row in saved.get("pd", []):
            if row.get("expires", 0) <= now:
                continue
            try:
                duid = bytes.fromhex(row["duid"])
                prefix = ipaddress.ip_network(row["prefix"], strict=False)
            except (KeyError, ValueError):
                continue
            self.engine.pd[(duid, int(row["iaid"]), row.get("parent") or str(prefix))] = {
                "prefix": prefix,
                "expires": row["expires"],
                "mac": row.get("mac") or "",
                "link_local": row.get("link_local") or "",
            }

    def _save_leases(self):
        na_rows = []
        for (duid, iaid), lease in self.engine.na.items():
            na_rows.append(
                {
                    "duid": duid.hex(),
                    "iaid": iaid,
                    "address": str(lease["address"]),
                    "expires": lease["expires"],
                    "mac": lease.get("mac") or "",
                    "link_local": lease.get("link_local") or "",
                }
            )
        pd_rows = []
        for (duid, iaid, parent), lease in self.engine.pd.items():
            pd_rows.append(
                {
                    "duid": duid.hex(),
                    "iaid": iaid,
                    "parent": parent,
                    "prefix": str(lease["prefix"]),
                    "expires": lease["expires"],
                    "mac": lease.get("mac") or "",
                    "link_local": lease.get("link_local") or "",
                }
            )
        temporary = LEASE_PATH.with_suffix(".tmp")
        temporary.write_text(json.dumps({"na": na_rows, "pd": pd_rows}) + "\n")
        os.chmod(temporary, 0o600)
        os.replace(temporary, LEASE_PATH)

    def _refresh(self, force_routes=False):
        onlink = read_onlink(self.iface)
        if onlink is None or (not onlink and self._onlink_miss < 3 and self._last_onlink):
            if onlink is not None:
                self._onlink_miss += 1
            onlink = list(self._last_onlink)
        elif onlink:
            self._last_onlink = onlink
            self._onlink_miss = 0
        delegated_dns = read_delegated(self.iface)
        if delegated_dns is None:
            delegated, dns = self._last_delegated, self._last_dns
        else:
            delegated, dns = delegated_dns
            if delegated:
                self._last_delegated = delegated
                self._last_dns = dns
            elif self._last_delegated:
                delegated, dns = self._last_delegated, self._last_dns
        if self.fixed_dns:
            dns = list(self.fixed_dns)
        if self.fixed_prefix is not None:
            chosen = next(
                (
                    row
                    for row in onlink
                    if row["network"] == self.fixed_prefix and row["valid"] > 0
                ),
                None,
            )
        else:
            chosen = next((row for row in onlink if row["valid"] > 0), None)
        network = chosen["network"] if chosen else None
        onlink_nets = [row["network"] for row in onlink]
        pool = spare_prefixes(delegated, onlink_nets)
        reserved = {row["address"] for row in onlink}
        self.engine.configure(
            network,
            chosen["preferred"] if chosen else 0,
            chosen["valid"] if chosen else 0,
            pool,
            reserved,
            dns,
            host_first=self.host_first,
            host_last=self.host_last,
        )
        self._onlink = chosen
        self._pool = pool
        dropped = self.engine.drop_unavailable()
        for lease in dropped:
            self._route("del", lease["prefix"], lease.get("link_local") or "")
        current = set()
        for prefix, link_local in self.engine.routes():
            current.add((str(prefix), link_local))
            if force_routes or (str(prefix), link_local) not in self.routes:
                self._route("replace", prefix, link_local)
        for prefix, link_local in self.routes - current:
            self._route("del", prefix, link_local)
        self.routes = current
        self._save_leases()
        self._write_status()

    def _route(self, action, prefix, link_local):
        if not link_local:
            return
        try:
            destination = ipaddress.ip_network(prefix, strict=False)
            gateway = ipaddress.IPv6Address(link_local)
        except ValueError:
            return
        if not gateway.is_link_local:
            return
        command = [
            _tool("ip"),
            "-6",
            "route",
            action,
            str(destination),
            "via",
            str(gateway),
            "dev",
            self.iface,
        ]
        done = subprocess.run(command, capture_output=True, text=True, check=False)
        if done.returncode != 0 and action == "replace":
            self._log(f"route {destination} via {gateway} failed: {(done.stderr or '').strip()}")

    def _write_status(self):
        network = self._onlink["network"] if self._onlink else None
        prefixes = [sub for _parent, sub in self._pool]
        payload = {
            "pid": os.getpid(),
            "iface": self.iface,
            "running": True,
            "address_range": format_address_range(network, self.host_first, self.host_last),
            "dns": [str(addr) for addr in self.engine.dns[:4]],
            "dns_fixed": bool(self.fixed_dns),
            "prefixes": [str(prefix) for prefix in prefixes],
            "prefix_label": format_prefixes(prefixes),
            "leases": self._public_leases(),
            "updated": int(time.time()),
        }
        temporary = STATUS_PATH.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload) + "\n")
        os.chmod(temporary, 0o644)
        os.replace(temporary, STATUS_PATH)

    def _public_leases(self):
        rows = []
        for row in self.engine.lease_views():
            rows.append(
                {
                    "mac": row.get("mac") or "",
                    "ipv6": row.get("ipv6") or "",
                    "prefixes": row.get("prefixes") or [],
                    "link_local": row.get("link_local") or "",
                }
            )
        return rows

    def _send_ra(self):
        chosen = self._onlink
        if not chosen or chosen["valid"] <= 0 or not self.ra_sock:
            return
        packet = build_ra(
            chosen["network"],
            chosen["preferred"],
            chosen["valid"],
            self.engine.dns[:3],
            min(chosen["valid"], 300) or 0,
        )
        if packet[6:8] == b"\0\0":
            return
        try:
            self.ra_sock.sendto(packet, ("ff02::1", 0, 0, self.ifindex))
        except OSError as exc:
            self._log(f"router advertisement failed: {exc}")

    def _on_packet(self, data, src):
        address = src[0].split("%", 1)[0]
        try:
            link_local = str(ipaddress.IPv6Address(address))
        except ValueError:
            return
        if not ipaddress.IPv6Address(link_local).is_link_local:
            return
        before = set(self.engine.routes())
        try:
            reply = self.engine.handle(data, link_local)
        except Exception as exc:
            self._log(f"ignored a DHCPv6 packet: {exc}")
            return
        if not reply:
            return
        try:
            self.sock.sendto(reply, src)
        except OSError as exc:
            self._log(f"reply failed: {exc}")
            return
        after = set(self.engine.routes())
        for prefix, gateway in before - after:
            self._route("del", prefix, gateway)
        for prefix, gateway in after - before:
            self._route("replace", prefix, gateway)
        self.routes = {(str(prefix), gateway) for prefix, gateway in after}
        self._save_leases()
        self._write_status()
        self._log(f"answered {link_local} type {data[0]}")

    def _sharing_gone(self):
        state = shared_still(self.iface)
        if state is None:
            self.misses += 1
            return self.misses >= 5
        self.misses = 0
        if state:
            return False
        self._log("sharing stopped")
        return True

    def _shutdown(self):
        for prefix, gateway in list(self.routes):
            self._route("del", prefix, gateway)
        self.routes.clear()
        if self.sock:
            self.sock.close()
        if self.ra_sock:
            self.ra_sock.close()
        try:
            STATUS_PATH.write_text(json.dumps({"pid": os.getpid(), "running": False, "iface": self.iface}) + "\n")
        except OSError:
            pass
        self._log("stopped")
        if self.log:
            self.log.close()


def self_test():
    delegated = [
        ipaddress.ip_network("2000:db8:0:d614::/62"),
        ipaddress.ip_network("fd04:1305:1778:14::/62"),
    ]
    onlink = [ipaddress.ip_network("2000:db8:0:d614::/64")]
    spares = spare_prefixes(delegated, onlink)
    global_spares = [sub for _parent, sub in spares if sub.is_global]
    assert [str(net) for net in global_spares] == [
        "2000:db8:0:d615::/64",
        "2000:db8:0:d616::/64",
        "2000:db8:0:d617::/64",
    ]
    assert all(not sub.overlaps(onlink[0]) for _parent, sub in spares)
    assert "d615::/64" in format_prefixes([sub for _parent, sub in spares])
    network = ipaddress.ip_network("2000:db8:0:d614::/64")
    assert format_address_range(network).startswith("2000:db8:0:d614::100")
    assert client_dns_config(["1.1.1.1", "1.0.0.1"]).startswith("dhcp-option=option:dns-server,1.1.1.1,1.0.0.1\n")
    assert "server=1.0.0.1\n" in client_dns_config(["1.1.1.1", "2606:4700:4700::1111", "1.0.0.1"])
    assert client_dns_config([]) == ""
    lan = lan_dhcp_config(
        [],
        [("02:11:22:33:44:55", "10.42.0.50", "asus")],
        "10.42.0.1",
    )
    assert "dhcp-host=02:11:22:33:44:55,10.42.0.50,asus" in lan
    assert "address=/asus.lan/10.42.0.50" in lan
    assert "address=/connectite.lan/10.42.0.1" in lan
    assert "dhcp-option=option:ntp-server,10.42.0.1" in lan
    assert lan_dhcp_config([], [], "") == ""
    reply = ntp_reply(b"\x23" + b"\x00" * 47, 1_700_000_000.5)
    assert reply is not None and len(reply) == 48 and reply[0] & 7 == 4
    packet = build_ra(network, 120, 280, [ipaddress.IPv6Address("2001:db8::53")], 180)
    assert packet[0] == 134
    assert packet[5] & 0xC0 == 0xC0
    assert packet[16] == 3 and packet[19] & 0xC0 == 0xC0

    engine = Engine(server_duid("00:e0:4c:6d:4e:16"))
    engine.configure(network, 120, 280, spares, {ipaddress.IPv6Address("2000:db8:0:d614::1")}, [])
    client = b"\x00\x03\x00\x01\xf0\x2f\x74\x91\x43\x50"
    solicit = bytes([SOLICIT, 0, 0, 7]) + opt(CLIENTID, client) + opt(IA_NA, struct.pack("!III", 1, 0, 0))
    solicit += opt(IA_PD, struct.pack("!III", 2, 0, 0)) + opt(RAPID_COMMIT, b"")
    reply = engine.handle(solicit, "fe80::1")
    assert reply[0] == REPLY
    options = parse_options(reply[4:])
    na = option(options, IA_NA)
    iaid, _t1, _t2, inner = _parse_ia(na)
    assert iaid == 1
    address = _ia_addresses(inner)[0]
    assert address in network
    assert address != ipaddress.IPv6Address("2000:db8:0:d614::1")
    host = int(address) - int(network.network_address)
    assert HOST_FIRST <= host <= HOST_LAST
    limited = Engine(engine.server_id)
    limited.configure(network, 120, 280, [], set(), [], host_first=0x10, host_last=0x12)
    limited_reply = limited.handle(
        bytes([SOLICIT, 0, 0, 11]) + opt(CLIENTID, client) + opt(IA_NA, struct.pack("!III", 9, 0, 0)) + opt(RAPID_COMMIT, b""),
        "fe80::9",
    )
    limited_address = _ia_addresses(_parse_ia(option(parse_options(limited_reply[4:]), IA_NA))[3])[0]
    limited_host = int(limited_address) - int(network.network_address)
    assert 0x10 <= limited_host <= 0x12
    pd = option(options, IA_PD)
    _iaid, _t1, _t2, pd_inner = _parse_ia(pd)
    given = []
    for code, payload in pd_inner:
        if code == IAPREFIX:
            given.append(ipaddress.ip_network((ipaddress.IPv6Address(payload[9:25]), payload[8]), strict=False))
    assert ipaddress.ip_network("2000:db8:0:d615::/64") in given
    assert network not in given
    renew = bytes([RENEW, 0, 0, 8]) + opt(CLIENTID, client) + opt(SERVERID, engine.server_id)
    renew += opt(IA_NA, struct.pack("!III", 1, 0, 0) + opt(IAADDR, socket.inet_pton(socket.AF_INET6, str(address)) + struct.pack("!II", 0, 0)))
    renewed = engine.handle(renew, "fe80::1")
    assert _ia_addresses(_parse_ia(option(parse_options(renewed[4:]), IA_NA))[3]) == [address]
    other = b"\x00\x03\x00\x01\x02\x00\x00\x00\x00\x02"
    second = bytes([SOLICIT, 0, 0, 9]) + opt(CLIENTID, other) + opt(IA_PD, struct.pack("!III", 2, 0, 0))
    second_reply = engine.handle(second, "fe80::2")
    second_pd = _parse_ia(option(parse_options(second_reply[4:]), IA_PD))[3]
    second_prefixes = [
        ipaddress.ip_network((ipaddress.IPv6Address(payload[9:25]), payload[8]), strict=False)
        for code, payload in second_pd
        if code == IAPREFIX and payload[8] == 64 and ipaddress.IPv6Address(payload[9:25]).is_global
    ]
    assert second_prefixes and second_prefixes[0] not in given
    release = bytes([RELEASE, 0, 0, 1]) + opt(CLIENTID, client) + opt(IA_PD, struct.pack("!III", 2, 0, 0))
    assert engine.handle(release, "fe80::1")[0] == REPLY
    assert engine.handle(b"\x01\x00", "fe80::1") is None
    assert engine.handle(bytes([ADVERTISE, 0, 0, 1]) + opt(CLIENTID, client), "fe80::1") is None
    empty = Engine(engine.server_id)
    empty.configure(network, 120, 280, [], set(), [])
    no_prefix = empty.handle(
        bytes([SOLICIT, 1, 2, 3]) + opt(CLIENTID, client) + opt(IA_PD, struct.pack("!III", 4, 0, 0)),
        "fe80::1",
    )
    status = option(_parse_ia(option(parse_options(no_prefix[4:]), IA_PD))[3], STATUS)
    assert status[:2] == struct.pack("!H", NOPREFIX)


NTP_UNIX = 2208988800


def ntp_reply(query, now):
    """A minimal server reply. Clients only need the current time."""
    if len(query) < 48:
        return None
    version = (query[0] >> 3) & 7 or 4
    seconds = int(now + NTP_UNIX)
    fraction = int((now - int(now)) * 2**32) & 0xFFFFFFFF
    stamp = struct.pack("!II", seconds, fraction)
    packet = bytearray(48)
    packet[0] = (version << 3) | 4
    packet[1] = 4
    packet[2] = 6
    packet[3] = 0xE6
    packet[12:16] = b"LOCL"
    packet[16:24] = stamp
    packet[24:32] = query[40:48]
    packet[32:40] = stamp
    packet[40:48] = stamp
    return bytes(packet)


def _battery_line():
    root = Path("/sys/class/power_supply")
    if not root.is_dir():
        return ""
    for supply in sorted(root.iterdir()):
        try:
            kind = (supply / "type").read_text().strip()
            capacity = (supply / "capacity").read_text().strip()
            status = (supply / "status").read_text().strip()
        except OSError:
            continue
        if kind == "Battery":
            return f"Battery {capacity}% ({status})"
    return ""


def router_page(lan_address, port=53902):
    """Plain status page for phones on the LAN. It does not include the Wi-Fi password."""
    route = ""
    try:
        route = subprocess.run(
            ["ip", "-4", "route", "show", "default"],
            capture_output=True,
            text=True,
            check=False,
            timeout=3,
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        route = ""
    neighbors = ""
    try:
        neighbors = subprocess.run(
            ["ip", "neigh", "show"],
            capture_output=True,
            text=True,
            check=False,
            timeout=3,
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        neighbors = ""
    wan = html.escape(route or "No internet. This computer is the network.")
    clients = html.escape(neighbors or "No devices yet.")
    battery = html.escape(_battery_line())
    gateway = html.escape(lan_address or "")
    port_suffix = "" if int(port or 53902) == 80 else f":{int(port)}"
    body = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'><title>Connectite</title></head><body>"
        "<h1>Connectite</h1>"
        f"<p>Gateway {gateway}</p>"
        f"<p>{battery}</p>"
        f"<p>WAN</p><pre>{wan}</pre>"
        f"<p>Devices</p><pre>{clients}</pre>"
        f"<p>Names such as connectite.lan (status page http://connectite.lan{port_suffix}/) work after a device takes a new address.</p>"
        "</body></html>"
    )
    payload = body.encode()
    header = (
        "HTTP/1.1 200 OK\r\n"
        "Content-Type: text/html; charset=utf-8\r\n"
        "Connection: close\r\n"
        f"Content-Length: {len(payload)}\r\n"
        "\r\n"
    ).encode()
    return header + payload


class Router:
    """Stay awake and serve the status page.

    This is separate from IPv6 DHCP so closing the window does not drop it,
    and stopping it does not stop address assignment.
    """

    def __init__(self, lan_address="", stay_awake=False, foreground=False):
        self.lan = lan_address
        self.stay_awake = stay_awake
        self.foreground = foreground
        self.stop = False
        self.ntp = None
        self.http = None
        self.inhibit = None
        self.log = None
        self.lock = None
        self.ntp_ok = False
        self.page_ok = False
        self.http_port = 53902

    def serve(self):
        if os.geteuid() != 0:
            raise SystemExit("Router services have to run as root.")
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        self._lock()
        self._open_log()
        self._bind()
        if not self.foreground:
            self._detach()
        self._write_status()
        self._inhibit()
        self._update_status_stay_awake()
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)
        self._log("router services up")
        try:
            while not self.stop:
                watch = [sock for sock in (self.ntp, self.http) if sock is not None]
                readable, _w, _e = select.select(watch, [], [], 2) if watch else ([], [], [])
                if not watch:
                    time.sleep(2)
                for sock in readable:
                    if sock is self.ntp:
                        self._on_ntp(sock)
                    elif sock is self.http:
                        self._on_http(sock)
        finally:
            self._shutdown()

    def _on_signal(self, _signum, _frame):
        self.stop = True

    def _lock(self):
        import fcntl

        ROUTER_LOCK.parent.mkdir(parents=True, exist_ok=True)
        self.lock = ROUTER_LOCK.open("a+")
        try:
            fcntl.flock(self.lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(0)

    def _open_log(self):
        self.log = ROUTER_LOG.open("a", encoding="utf-8")

    def _log(self, message):
        if not self.log:
            return
        self.log.write(time.strftime("%Y-%m-%d %H:%M:%S") + " " + message + "\n")
        self.log.flush()

    def _bind(self):
        if not self.lan:
            return
        try:
            ntp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            ntp.bind((self.lan, 123))
            self.ntp = ntp
            self.ntp_ok = True
        except OSError as exc:
            self._log(f"UDP 123 did not bind: {exc}")
        last_exc = None
        for port in STATUS_HTTP_PORTS:
            http = None
            try:
                http = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                http.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                http.bind((self.lan, port))
                self.http_port = http.getsockname()[1]
                http.listen(8)
                self.http = http
                self.page_ok = True
                return
            except OSError as exc:
                last_exc = exc
                if http is not None:
                    try:
                        http.close()
                    except OSError:
                        pass
        self._log(f"status page did not bind: {last_exc}")

    def _inhibit(self):
        if not self.stay_awake:
            return
        inhibit = shutil.which("systemd-inhibit")
        if not inhibit:
            self._log("stay awake is unavailable")
            self.stay_awake = False
            return
        self.inhibit = subprocess.Popen(
            [
                inhibit,
                "--what=sleep:idle:handle-lid-switch",
                "--who=Connectite",
                "--why=Routing the network",
                "--mode=block",
                "--",
                "sleep",
                "infinity",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        )
        time.sleep(0.2)
        if self.inhibit.poll() is not None:
            self._log("stay awake did not start")
            self.stay_awake = False

    def _update_status_stay_awake(self):
        payload = {
            "pid": os.getpid(),
            "running": True,
            "lan": self.lan,
            "stay_awake": bool(self.stay_awake and self.inhibit and self.inhibit.poll() is None),
            "ntp": self.ntp_ok,
            "page": self.page_ok,
            "page_port": self.http_port if self.page_ok else 0,
        }
        temporary = ROUTER_STATUS.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload) + "\n")
        os.chmod(temporary, 0o644)
        os.replace(temporary, ROUTER_STATUS)

    def _detach(self):
        read_end, write_end = os.pipe()
        pid = os.fork()
        if pid > 0:
            os.close(write_end)
            status = os.read(read_end, 1)
            os._exit(0 if status == b"1" else 1)
        os.close(read_end)
        os.setsid()
        self._ready = write_end

    def _write_status(self):
        ROUTER_PID.write_text(str(os.getpid()) + "\n")
        os.chmod(ROUTER_PID, 0o644)
        payload = {
            "pid": os.getpid(),
            "running": True,
            "lan": self.lan,
            "stay_awake": bool(self.stay_awake and self.inhibit and self.inhibit.poll() is None),
            "ntp": self.ntp_ok,
            "page": self.page_ok,
            "page_port": self.http_port if self.page_ok else 0,
        }
        temporary = ROUTER_STATUS.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload) + "\n")
        os.chmod(temporary, 0o644)
        os.replace(temporary, ROUTER_STATUS)
        if getattr(self, "_ready", None):
            os.write(self._ready, b"1")
            os.close(self._ready)
            self._ready = None
        if not self.foreground:
            null = os.open(os.devnull, os.O_RDONLY)
            os.dup2(null, 0)
            os.close(null)
        if not self.foreground and self.log:
            os.dup2(self.log.fileno(), 1)
            os.dup2(self.log.fileno(), 2)

    def _on_ntp(self, sock):
        try:
            data, src = sock.recvfrom(512)
        except OSError:
            return
        reply = ntp_reply(data, time.time())
        if reply:
            try:
                sock.sendto(reply, src)
            except OSError:
                return

    def _on_http(self, sock):
        try:
            conn, _addr = sock.accept()
        except OSError:
            return
        threading.Thread(target=self._serve_http, args=(conn,), daemon=True).start()

    def _serve_http(self, conn):
        with conn:
            conn.settimeout(2)
            try:
                conn.recv(2048)
                conn.sendall(router_page(self.lan, port=self.http_port))
            except OSError:
                return

    def _shutdown(self):
        if self.inhibit and self.inhibit.poll() is None:
            try:
                os.killpg(self.inhibit.pid, signal.SIGTERM)
            except OSError:
                self.inhibit.terminate()
            try:
                self.inhibit.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.inhibit.pid, signal.SIGKILL)
                except OSError:
                    self.inhibit.kill()
        for sock in (self.ntp, self.http):
            if sock is not None:
                sock.close()
        ROUTER_PID.unlink(missing_ok=True)
        ROUTER_STATUS.unlink(missing_ok=True)
        self._log("router services stopped")


def _router_cmdline(pid):
    try:
        command = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode()
    except OSError:
        return ""
    return command


def stop_router_process():
    try:
        pid = int(ROUTER_PID.read_text().strip())
    except (OSError, ValueError):
        return 0
    command = _router_cmdline(pid)
    if "--router" not in command:
        return 0
    os.kill(pid, signal.SIGTERM)
    for _ in range(30):
        try:
            os.kill(pid, 0)
        except OSError:
            return 0
        time.sleep(0.1)
    os.kill(pid, signal.SIGKILL)
    return 0


def main(argv):
    parser = argparse.ArgumentParser(
        description="Connectite helper for IPv6 DHCP, the status page, and stay-awake"
    )
    parser.add_argument("--iface")
    parser.add_argument("--upstream", default="")
    parser.add_argument("--stop", action="store_true")
    parser.add_argument("--install-system", action="store_true")
    parser.add_argument("--foreground", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--dns", action="append", default=[])
    parser.add_argument("--prefix", default="")
    parser.add_argument("--host-first", type=int, default=HOST_FIRST)
    parser.add_argument("--host-last", type=int, default=HOST_LAST)
    parser.add_argument("--client-dns", action="store_true")
    parser.add_argument("--client-dns-server", action="append", default=[])
    parser.add_argument("--dhcp-host", action="append", default=[])
    parser.add_argument("--lan-gateway", default="")
    parser.add_argument("--router", action="store_true")
    parser.add_argument("--router-stop", action="store_true")
    parser.add_argument("--stop-all", action="store_true")
    parser.add_argument("--lan-address", default="")
    parser.add_argument("--stay-awake", action="store_true")
    args = parser.parse_args(argv)
    if args.self_test:
        self_test()
        print("ok")
        return 0
    if args.install_system:
        install_system_files()
        return 0
    if args.client_dns:
        hosts = []
        try:
            for item in args.dhcp_host:
                parts = item.split(",")
                if len(parts) not in {2, 3}:
                    raise ValueError("Pinned device is not usable.")
                hosts.append((parts[0], parts[1], parts[2] if len(parts) == 3 else ""))
            write_lan_dhcp(args.client_dns_server, hosts, args.lan_gateway)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        return 0
    if args.stop_all:
        if os.geteuid() != 0:
            raise SystemExit("Stopping Connectite helpers needs root.")
        stop_running()
        stop_router_process()
        CLIENT_DNS_FILE.unlink(missing_ok=True)
        return 0
    if args.router_stop:
        return stop_router_process()
    if args.router:
        address = ""
        if args.lan_address:
            try:
                address = str(ipaddress.IPv4Address(args.lan_address))
            except ValueError as exc:
                raise SystemExit("Router services were given an address they cannot use.") from exc
        Router(address, stay_awake=args.stay_awake, foreground=args.foreground).serve()
        return 0
    if args.stop:
        return stop_running()
    if not args.iface:
        parser.error("--iface is required")
    try:
        iface = check_iface(args.iface)
        upstream = check_iface(args.upstream) if args.upstream else ""
    except ValueError:
        raise SystemExit("IPv6 DHCP was given an unknown adapter.")
    try:
        chosen_dns = [ipaddress.ip_address(item) for item in args.dns]
    except ValueError as exc:
        raise SystemExit("IPv6 DHCP was given a DNS address it cannot use.") from exc
    if args.host_first < 1 or args.host_last < args.host_first or args.host_last - args.host_first + 1 > 65536:
        raise SystemExit("IPv6 DHCP was given an address range it cannot use.")
    prefix = ""
    if args.prefix:
        try:
            network = ipaddress.ip_network(args.prefix, strict=False)
        except ValueError as exc:
            raise SystemExit("IPv6 DHCP was given a prefix it cannot use.") from exc
        if network.prefixlen != 64 or network.is_link_local or network.is_multicast or network.is_loopback:
            raise SystemExit("IPv6 DHCP was given a prefix it cannot use.")
        prefix = str(network)
    Service(
        iface,
        upstream,
        foreground=args.foreground,
        dns=chosen_dns,
        prefix=prefix,
        host_first=args.host_first,
        host_last=args.host_last,
    ).serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

