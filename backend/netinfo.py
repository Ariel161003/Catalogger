"""Find the IPv4 address this machine got from the DHCP server.

A PC can have several DHCP addresses (e.g. a real LAN plus a USB / virtual adapter), so we pick:
  1. a DHCP address on the interface named in the config (if one is named), else
  2. the DHCP address on the interface that holds the default route, else
  3. any other non-link-local DHCP address, else
  4. the default-route address even if it is static (with a warning).

Windows: Get-NetIPAddress / Get-NetRoute.  Linux: `ip -4 -o addr show dynamic` (DHCP leases are "dynamic").
"""
from __future__ import annotations

import ipaddress
import json
import platform
import re
import socket
import subprocess
from dataclasses import dataclass


@dataclass(frozen=True)
class Addr:
    ip: str
    prefix: int
    interface: str
    dhcp: bool
    default_route: bool = False

    @property
    def network(self) -> ipaddress.IPv4Network:
        return ipaddress.ip_network(f"{self.ip}/{self.prefix}", strict=False)

    @property
    def link_local(self) -> bool:
        return ipaddress.ip_address(self.ip).is_link_local

    def __str__(self):
        return f"{self.ip}/{self.prefix} on '{self.interface}'" + (" (DHCP)" if self.dhcp else " (static)")


def _run(cmd: list[str], timeout=10) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _windows_addresses() -> list[Addr]:
    ps = ("$r = Get-NetRoute -DestinationPrefix 0.0.0.0/0 -ErrorAction SilentlyContinue | Sort-Object RouteMetric | "
          "Select-Object -ExpandProperty InterfaceIndex; "
          "Get-NetIPAddress -AddressFamily IPv4 | ForEach-Object { [pscustomobject]@{ ip = $_.IPAddress; "
          "prefix = [int]$_.PrefixLength; iface = $_.InterfaceAlias; dhcp = ([string]$_.PrefixOrigin -eq 'Dhcp'); "
          "dr = ($r -contains $_.InterfaceIndex) } } | ConvertTo-Json -Compress")
    out = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps])
    try:
        data = json.loads(out or "[]")
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        data = [data]
    return [Addr(d["ip"], int(d["prefix"]), d["iface"], bool(d["dhcp"]), bool(d["dr"])) for d in data]


def _linux_addresses() -> list[Addr]:
    out = _run(["ip", "-4", "-o", "addr", "show"])
    default_ifaces = set(re.findall(r"default via \S+ dev (\S+)", _run(["ip", "-4", "route", "show", "default"])))
    res = []
    for line in out.splitlines():
        m = re.search(r"^\d+:\s+(\S+)\s+inet\s+([\d.]+)/(\d+)", line)
        if m:
            res.append(Addr(m[2], int(m[3]), m[1], " dynamic" in line, m[1] in default_ifaces))
    return res


def default_route_ip() -> str | None:
    """Address the OS would use to reach the outside (no packet is sent)."""
    for target in ("8.8.8.8", "10.255.255.255"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((target, 1))
                ip = s.getsockname()[0]
                if not ip.startswith("127."):
                    return ip
        except OSError:
            continue
    return None


def all_addresses() -> list[Addr]:
    system = platform.system()
    addrs = _windows_addresses() if system == "Windows" else _linux_addresses() if system == "Linux" else []
    if not addrs:   # unknown OS / tools missing: we can still find the default-route address
        ip = default_route_ip()
        if ip:
            addrs = [Addr(ip, 24, "?", dhcp=False, default_route=True)]
    return [a for a in addrs if not a.ip.startswith("127.")]


def pick_dhcp_address(interface: str = "") -> tuple[Addr | None, list[str]]:
    """Returns (address, notes). Notes explain the choice / problems, for the startup log."""
    addrs = all_addresses()
    notes = []
    dhcp = [a for a in addrs if a.dhcp]
    if interface:
        named = [a for a in addrs if a.interface.lower() == interface.lower()]
        if named:
            pick = next((a for a in named if a.dhcp), named[0])
            if not pick.dhcp:
                notes.append(f"interface '{interface}' has no DHCP address; using its static address")
            return pick, notes
        notes.append(f"interface '{interface}' from config not found; choosing automatically")
    for pool in ([a for a in dhcp if a.default_route and not a.link_local],
                 [a for a in dhcp if not a.link_local]):
        if pool:
            if len(pool) > 1:
                notes.append("several DHCP addresses: " + ", ".join(map(str, pool)) + " - set [network] interface to choose")
            return pool[0], notes
    dr = next((a for a in addrs if a.default_route), None)
    if dr:
        notes.append(f"no DHCP address found; using the default-route address {dr}")
        return dr, notes
    notes.append("no network address found")
    return None, notes


if __name__ == "__main__":   # python backend/netinfo.py  -> show what would be chosen
    for a in all_addresses():
        print(("* " if a.default_route else "  ") + str(a))
    chosen, why = pick_dhcp_address()
    print("chosen:", chosen, *why, sep="\n  ")
