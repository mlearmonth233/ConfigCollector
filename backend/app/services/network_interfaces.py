"""Enumerates the machine ConfigCollector's backend runs on - not the
devices being managed - so the user can pick which of this host's own
network interfaces devices should use to reach the firmware-push
transfer server (TFTP/FTP/SCP). This matters because a multi-homed host
(e.g. one NIC on an IT segment, another on OT) can be reachable from a
target device on only one of its addresses - there's no single "right"
answer to guess, so it's a per-job choice rather than a fixed setting.
"""

import re
import socket
from dataclasses import dataclass

import psutil


@dataclass(frozen=True)
class NetworkInterface:
    name: str
    address: str
    vpn: bool = False


# Adapter names that are almost certainly a VPN tunnel - best effort only
# (Windows often names a VPN adapter just "Ethernet 3"), used to label and
# sort the list, never to hide anything.
_VPN_NAME = re.compile(
    r"vpn|anyconnect|secure client|cisco|globalprotect|pangp|zscaler|forti|wireguard|wintun|"
    r"openvpn|\btap|\btun|utun|ppp|ipsec|netskope|nordlynx|tailscale|zerotier",
    re.IGNORECASE,
)


def looks_like_vpn(name: str) -> bool:
    return bool(_VPN_NAME.search(name))


def list_network_interfaces() -> list[NetworkInterface]:
    """Every non-loopback IPv4 address on this machine, one entry per
    (interface, address) pair - a NIC with multiple IPv4 addresses appears
    once per address. Loopback (127.0.0.0/8) is excluded since a device on
    the network could never actually reach it."""
    interfaces: list[NetworkInterface] = []
    for name, addrs in psutil.net_if_addrs().items():
        for addr in addrs:
            if addr.family != socket.AF_INET:
                continue
            if addr.address.startswith("127."):
                continue
            interfaces.append(NetworkInterface(name=name, address=addr.address, vpn=looks_like_vpn(name)))
    # VPN adapters first - when one's up it's usually the one remote
    # devices can reach this machine on.
    return sorted(interfaces, key=lambda i: not i.vpn)
