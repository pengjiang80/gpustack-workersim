import json
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("slot,expected", [(0, "10.250.0.1"), (99, "10.250.0.100")])
def test_worker_cidr_maps_to_real_node_address(config, slot, expected):
    from workersim.config import WorkerGroup

    config.worker_groups = [WorkerGroup(count=100)]
    config.network.worker_ip_cidr = "10.250.0.0/24"
    config.network.api_port_base = 32100
    config.network.metrics_port_base = 32200
    config.network.control_port = 32300
    config.validate()
    assert config.network.ip_for_slot(slot) == expected


@pytest.mark.parametrize("cidr", ["10.0.0.0/32", "8.8.8.0/24", "2001:db8::/64"])
def test_invalid_node_subnets(config, cidr):
    config.network.worker_ip_cidr = cidr
    with pytest.raises(ValueError):
        config.validate()


def test_virtual_network_refuses_overlapping_routes():
    from scripts.configure_virtual_network import plan

    routes = [{"dst": "172.17.0.0/16", "dev": "docker0"}]
    addresses = plan("10.250.0.0/24", 100, routes, "workersim0")
    assert addresses[0] == "10.250.0.1" and addresses[-1] == "10.250.0.100"
    with pytest.raises(ValueError, match="overlaps"):
        plan("172.17.1.0/24", 100, routes, "workersim0")
    with pytest.raises(ValueError, match="RFC1918"):
        plan("8.8.8.0/24", 100, routes, "workersim0")


class FakeIp:
    """iproute2 stand-in: records commands and makes added aliases local."""

    def __init__(self, links=(), local=()):
        self.links, self.local, self.calls = list(links), set(local), []

    def __call__(self, *args, stdin=None):
        self.calls.append(args)
        if args[:2] == ("-j", "-4"):
            return json.dumps([{"dst": "172.17.0.0/16", "dev": "docker0"},
                               {"dst": "10.250.0.1", "dev": "workersim0"}])
        if "link" in args and "show" in args:
            return json.dumps(self.links)
        if args[:2] == ("link", "add"):
            self.links.append({"ifname": args[2], "linkinfo": {"info_kind": "dummy"}})
        if args[:1] == ("link",) and "alias" in args:
            self.links[-1]["ifalias"] = args[-1]
        if args[:2] == ("link", "del"):
            self.links = [x for x in self.links if x["ifname"] != args[2]]
        if args == ("-batch", "-"):
            self.local |= {line.split()[2].split("/")[0] for line in stdin.splitlines()}
        return ""


@pytest.fixture
def fake_ip(monkeypatch):
    from workersim import host_network

    ip = FakeIp(local={"10.250.0.1"})
    monkeypatch.setattr(host_network, "_ip", ip)
    monkeypatch.setattr(host_network, "is_local", lambda a: a in ip.local)
    monkeypatch.setattr(host_network.shutil, "which", lambda name: "/usr/sbin/ip")
    return ip


def test_worker_ip_aliases_are_added_once_on_an_owned_dummy(fake_ip):
    from workersim.host_network import OWNER, ensure, teardown

    result = ensure("10.250.0.0/22", 300, "workersim0")
    assert result["added"] == 299 and result["last"] == "10.250.1.44"
    assert ("link", "add", "workersim0", "type", "dummy") in fake_ip.calls
    assert fake_ip.links == [{"ifname": "workersim0", "ifalias": OWNER,
                              "linkinfo": {"info_kind": "dummy"}}]
    batch = [c for c in fake_ip.calls if c[0] == "-batch"]
    assert len(batch) == 1
    # A restart with every address in place makes no changes at all.
    fake_ip.calls.clear()
    assert ensure("10.250.0.0/22", 300, "workersim0")["added"] == 0
    assert fake_ip.calls == []
    assert teardown("workersim0") and fake_ip.links == []
    assert not teardown("workersim0")


def test_worker_ip_aliases_never_touch_foreign_interfaces(fake_ip):
    from workersim.host_network import ensure, teardown

    fake_ip.links.append({"ifname": "workersim0", "linkinfo": {"info_kind": "bridge"}})
    with pytest.raises(RuntimeError, match="not a WorkerSim dummy"):
        ensure("10.250.0.0/24", 10, "workersim0")
    with pytest.raises(RuntimeError, match="not a WorkerSim dummy"):
        teardown("workersim0")
    with pytest.raises(ValueError, match="overlaps"):
        ensure("172.17.5.0/24", 10, "workersim1")
    assert not any(c[:2] == ("link", "add") or c[0] == "-batch" for c in fake_ip.calls)


def test_missing_privileges_explain_the_docker_flags(monkeypatch):
    from workersim import host_network

    def run(*args, **kwargs):
        return SimpleNamespace(returncode=2, stdout="",
                               stderr="RTNETLINK answers: Operation not permitted\n")

    monkeypatch.setattr(host_network.subprocess, "run", run)
    with pytest.raises(PermissionError, match="--privileged"):
        host_network._ip("link", "add", "workersim0", "type", "dummy")


def test_default_shared_ip_port_blocks_and_unique_ip_reuse():
    from workersim.config import NetworkConfig

    network = NetworkConfig()
    assert network.instance_ports_for_slot(0) == (40000, 40019)
    assert network.instance_ports_for_slot(1) == (40020, 40039)
    assert network.instance_ports_for_slot(999) == (59980, 59999)
    network.worker_ip_cidr = "10.250.0.0/24"
    assert network.instance_ports_for_slot(99) == (40000, 40019)
