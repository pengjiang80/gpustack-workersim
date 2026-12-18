"""Give every simulated Worker its own node IP on a WorkerSim-owned dummy interface.

A real GPUStack Worker owns one address, and the Server allocates inference ports
per address. With ``worker_ip_cidr`` each Worker gets a /32 alias on a dummy link,
so the Server sees distinct nodes that reuse the same ports, as separate machines do.
Only an existing, WorkerSim-owned dummy interface is ever modified or removed.
Uses iproute2 (included in the GPUStack image). Linux only.
"""

import ipaddress
import json
import re
import shutil
import socket
import subprocess

OWNER = "gpustack-workersim"
PRIVATE = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
PRIVILEGE_HINT = (
    "Creating the Worker IP aliases needs root with CAP_NET_ADMIN in the host network "
    "namespace: docker run --network host --privileged (or --cap-add NET_ADMIN). "
    "Or run scripts/configure_virtual_network.py once on the host."
)


def addresses(cidr: str, count: int) -> list[str]:
    network = ipaddress.ip_network(cidr)
    return [str(network.network_address + slot + 1) for slot in range(count)]


def plan(cidr, count, routes, interface):
    network = ipaddress.ip_network(cidr)
    if not isinstance(network, ipaddress.IPv4Network) or not any(
        network.subnet_of(ipaddress.ip_network(private)) for private in PRIVATE
    ):
        raise ValueError("Use an RFC1918 IPv4 subnet")
    if not 1 <= count <= 1000 or network.num_addresses - 2 < count:
        raise ValueError(
            f"{cidr} has {max(network.num_addresses - 2, 0)} usable addresses; "
            f"{count} Workers need a larger subnet (a /22 holds 1000)"
        )
    if not re.fullmatch(r"workersim[a-z0-9]{0,6}", interface):
        raise ValueError("Interface must have a workersim prefix and at most 15 characters")
    for route in routes:
        destination = route.get("dst", "default")
        if destination == "default" or route.get("dev") == interface:
            continue
        existing = ipaddress.ip_network(destination, strict=False)
        if existing.version == 4 and network.overlaps(existing):
            raise ValueError(f"Subnet overlaps existing route {destination} on {route.get('dev')}")
    return addresses(cidr, count)


def is_local(address: str) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind((address, 0))
        return True
    except OSError:
        return False


def _ip(*args, stdin=None):
    result = subprocess.run(["ip", *args], input=stdin, capture_output=True, text=True, check=False)
    if result.returncode:
        error = (result.stderr or result.stdout).strip().splitlines()
        message = error[-1] if error else f"exit {result.returncode}"
        if "not permitted" in message.lower():
            raise PermissionError(f"ip {args[0]}: {message}. {PRIVILEGE_HINT}")
        raise RuntimeError(f"ip {' '.join(args[:3])}: {message}")
    return result.stdout


def _owned_link(interface):
    links = json.loads(_ip("-d", "-j", "link", "show") or "[]")
    link = next((item for item in links if item.get("ifname") == interface), None)
    if link is not None and (
        link.get("ifalias") != OWNER or link.get("linkinfo", {}).get("info_kind") != "dummy"
    ):
        raise RuntimeError(f"{interface} exists but is not a WorkerSim dummy; not changing it")
    return link


def ensure(cidr: str, count: int, interface: str = "workersim0") -> dict:
    """Idempotently make the first ``count`` addresses of ``cidr`` local to this host."""
    network = ipaddress.ip_network(cidr)
    wanted = addresses(cidr, count)
    absent = [a for a in wanted if not is_local(a)]
    summary = {"interface": interface, "first": wanted[0], "last": wanted[-1], "count": count}
    if network.is_loopback and not absent:
        return summary | {"added": 0, "note": "loopback addresses are always local"}
    if not absent:
        return summary | {"added": 0}
    if shutil.which("ip") is None:
        raise RuntimeError("iproute2 (the ip command) is required to add Worker IP aliases")
    plan(
        cidr, count, json.loads(_ip("-j", "-4", "route", "show", "table", "all") or "[]"), interface
    )
    if _owned_link(interface) is None:
        _ip("link", "add", interface, "type", "dummy")
        _ip("link", "set", "dev", interface, "alias", OWNER)
    _ip("link", "set", "dev", interface, "up")
    _ip("-batch", "-", stdin="".join(f"address replace {a}/32 dev {interface}\n" for a in absent))
    still = [a for a in absent if not is_local(a)]
    if still:
        raise RuntimeError(f"{len(still)} Worker IP aliases are still missing, e.g. {still[0]}")
    return summary | {"added": len(absent)}


def teardown(interface: str = "workersim0") -> bool:
    """Remove the WorkerSim dummy interface and all its aliases. False if absent."""
    if shutil.which("ip") is None or _owned_link(interface) is None:
        return False
    _ip("link", "del", interface)
    return True
