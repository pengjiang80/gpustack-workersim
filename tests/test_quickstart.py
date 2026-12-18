"""GPUStack Add Worker style startup: argument mapping, presets and host setup."""

import asyncio

import pytest
from conftest import eventually

from workersim.fleet import Fleet
from workersim.quickstart import (
    HOST_PRESETS,
    build_config,
    describe,
    is_native_invocation,
    merge_ranges,
    parse,
    reserve_ports,
)

# Arguments after the image in GPUStack 2.3.1's NVIDIA Add Worker command.
NATIVE = ["--server-url", "http://10.0.0.5", "--worker-ip", "10.0.0.9",
          "--advertise-address", "10.0.0.8"]


def config_for(argv, environ=None):
    args, unknown = parse(argv, environ or {})
    return build_config(args, environ or {}), unknown


def test_native_arguments_map_to_a_one_worker_default_fleet():
    assert is_native_invocation(NATIVE)
    assert not is_native_invocation(["--config", "x.yaml", "run"])
    config, unknown = config_for(NATIVE + ["--some-future-flag", "1"], {"GPUSTACK_TOKEN": "t"})
    assert unknown == ["--some-future-flag", "1"]
    assert config.server.url == "http://10.0.0.5"
    assert config.server.registration_token_env == "GPUSTACK_TOKEN"
    assert (config.network.worker_ip, config.network.advertise_address) == (
        "10.0.0.9", "10.0.0.8"
    )
    [group] = config.worker_groups
    assert group.count == 1 and group.gpu_profile == "h100-80gb"
    assert group.gpu_count == HOST_PRESETS["h100-80gb"]["gpu_count"]
    assert config.simulation.data_dir.replace("\\", "/").endswith("/workersim")


def test_profile_preset_with_field_overrides_and_worker_name_prefix():
    config, _ = config_for(NATIVE + [
        "--workers", "20", "--profile", "b300-288gb", "--gpus-per-worker", "4",
        "--gpu-memory-gib", "144", "--worker-name", "lab", "--label", "rack=a",
    ])
    [group] = config.worker_groups
    assert (group.count, group.gpu_count, group.gpu_memory_gib) == (20, 4, 144)
    assert group.cpu_cores == HOST_PRESETS["b300-288gb"]["cpu_cores"]
    assert group.labels == {"rack": "a"}
    assert config.workers()[0].name == "lab-001"
    assert describe(config)["devices"] == 80


def test_environment_variables_and_mixed_groups():
    environ = {
        "WORKERSIM_WORKERS": "3", "WORKERSIM_PROFILE": "rtx4090-24gb",
        "WORKERSIM_GROUPS": "workers=2,profile=ascend-910b4-64gb;workers=1,gpus=2,prefix=x",
    }
    config, _ = config_for(NATIVE + ["--worker-name", "lab"], environ)
    first, second = config.worker_groups
    assert (first.count, first.gpu_profile, first.name_prefix) == (2, "ascend-910b4-64gb", "lab-g1")
    assert (second.count, second.gpu_profile, second.gpu_count) == (1, "rtx4090-24gb", 2)
    assert [w.name for w in config.workers()] == ["lab-g1-001", "lab-g1-002", "x-001"]
    environ = {"WORKERSIM_WORKERS": "3", "WORKERSIM_PROFILE": "rtx4090-24gb"}
    config, _ = config_for(NATIVE, environ)
    assert config.worker_groups[0].count == 3


@pytest.mark.parametrize("argv,match", [
    (["--profile", "mi300x"], "Unknown profile"),
    (["--group", "workers=1,colour=red"], "Invalid --group"),
    (["--workers", "1001"], "1..1000"),
    (["--label", "novalue"], "Invalid --label"),
    (["--group", "ascend-910b4-64gb:1,compute-capability=8.0"], "requires an NVIDIA"),
    (["--group", "h100-80gb:1,compute-capability=sm90"], "look like"),
    (["--group", "h100-80gb:1,arch-family= "], "nonempty"),
    (["--group", "B300:2x8"], "Invalid --group"),
])
def test_invalid_quickstart_arguments(argv, match):
    with pytest.raises(ValueError, match=match):
        config_for(NATIVE + argv)


def test_group_shorthand_custom_gpu_and_labels():
    config, _ = config_for(NATIVE + [
        "--worker-name", "lab", "--label", "env=ci",
        "--group", "b300-288gb:3x4,label.pool=b300,label.env=perf",
        "--group", "a100-40gb:2,gpu-name=NVIDIA GeForce RTX 3090,gpu-memory-gib=24,"
                   "compute-capability=8.6,arch-family=Ampere,driver-version=535.0",
        "--group", "ascend-910b4-64gb",
    ])
    b300, rtx, npu = config.worker_groups
    assert (b300.count, b300.gpu_count, b300.labels) == (3, 4, {"env": "perf", "pool": "b300"})
    assert (rtx.count, rtx.gpu_count, rtx.labels) == (2, 8, {"env": "ci"})
    assert (npu.count, npu.gpu_count) == (1, 8)
    gpu = rtx.resolved_gpu_profile()
    assert (gpu["name"], gpu["memory_gib"], gpu["compute_capability"]) == (
        "NVIDIA GeForce RTX 3090", 24, "8.6"
    )
    assert (gpu["driver_version"], gpu["vendor"]) == ("535.0", "NVIDIA")
    assert [w.name for w in config.workers()][:4] == ["lab-g1-001", "lab-g1-002", "lab-g1-003",
                                                     "lab-g2-001"]
    summary = describe(config)
    assert summary["devices"] == 3 * 4 + 2 * 8 + 1 * 8
    assert summary["groups"][1]["compute_capability"] == "8.6"
    assert summary["groups"][0]["labels"] == {"env": "perf", "pool": "b300"}
    environ = {"WORKERSIM_GROUPS": "h100-80gb:2x8;rtx4090-24gb:1x2,prefix=edge"}
    config, _ = config_for(NATIVE, environ)
    assert [(g.gpu_profile, g.count, g.gpu_count) for g in config.worker_groups] == [
        ("h100-80gb", 2, 8), ("rtx4090-24gb", 1, 2)
    ]


def test_per_worker_ip_layout_from_cli_and_environment():
    argv = NATIVE + ["--workers", "300", "--worker-ip-cidr", "10.250.0.0/22"]
    config, _ = config_for(argv)
    assert config.network.ip_for_slot(299) == "10.250.1.44"
    native = describe(config, native=True)
    assert native["worker_ips"] == "10.250.0.1-10.250.1.44 on workersim0"
    assert native["ports"]["worker_api"] == "20100" and native["ports"]["metrics"] == "21100"
    assert native["ports"]["inference"] == "40000-40019"
    # Protocol Workers listen on 0.0.0.0, so their API ports stay per slot.
    assert describe(config)["ports"]["worker_api"] == "20100-20399"
    config, _ = config_for(NATIVE, {"WORKERSIM_WORKER_IP_CIDR": "10.250.0.0/24"})
    assert config.network.worker_ip_cidr == "10.250.0.0/24"
    assert describe(config, native=True)["worker_ips"].startswith("10.250.0.1-")
    with pytest.raises(ValueError, match="insufficient"):
        config_for(NATIVE + ["--workers", "300", "--worker-ip-cidr", "10.250.0.0/24"])


def test_port_reservation_merges_and_widens_source_range(tmp_path):
    (tmp_path / "ip_local_reserved_ports").write_text("8080,40000-40010\n")
    (tmp_path / "ip_local_port_range").write_text("32768 60999\n")
    config, _ = config_for(NATIVE + ["--workers", "1000"])
    outcome = reserve_ports(config, proc=tmp_path)
    reserved = (tmp_path / "ip_local_reserved_ports").read_text().strip()
    assert reserved == merge_ranges("8080", [(20099, 22099), (40000, 59999)])
    assert "widened" in outcome
    assert (tmp_path / "ip_local_port_range").read_text().split() == ["10240", "65535"]
    # Small fleets keep the host's source range.
    (tmp_path / "ip_local_port_range").write_text("32768 60999\n")
    config, _ = config_for(NATIVE + ["--workers", "2"])
    assert "widened" not in reserve_ports(config, proc=tmp_path)
    assert "not changed" in reserve_ports(config, proc=tmp_path / "missing")


@pytest.mark.asyncio
async def test_native_command_registers_fleet(config, control_plane, monkeypatch, tmp_path):
    monkeypatch.setenv("GPUSTACK_TOKEN", "registration-secret")
    args, _ = parse([
        "--server-url", config.server.url, "--worker-ip", "127.0.0.1", "--workers", "2",
        "--profile", "ascend-910b4-64gb", "--gpus-per-worker", "2", "--worker-name", "quick",
        "--data-dir", str(tmp_path), "--worker-port", str(config.network.api_port_base),
    ], {})
    quick = build_config(args, {"GPUSTACK_TOKEN": "registration-secret"})
    # Below Linux's ephemeral range (32768+): these bind 0.0.0.0, so an outbound socket
    # on the same port number would make the test flaky.
    quick.network.api_port_base = 31700
    quick.network.metrics_port_base = 31800
    quick.network.control_port = config.network.control_port
    quick.network.instance_port_start, quick.network.instance_port_end = 31000, 31019
    quick.validate()
    fleet = Fleet(quick)
    task = asyncio.create_task(fleet.run())
    try:
        await eventually(lambda: len(control_plane.statuses) == 2)
        names = sorted(w["name"] for w in control_plane.workers.values())
        assert names == ["quick-001", "quick-002"]
        status = next(iter(control_plane.statuses.values()))["status"]
        assert [d["name"] for d in status["gpu_devices"]] == ["Ascend 910B4"] * 2
    finally:
        fleet.stop.set()
        await task


@pytest.mark.parametrize("profile", sorted(HOST_PRESETS))
def test_every_profile_builds_and_reports_its_device(profile):
    from types import SimpleNamespace

    from workersim.config import PROFILES
    from workersim.worker import VirtualWorker

    config, _ = config_for(NATIVE + ["--profile", profile, "--workers", "2"])
    template = PROFILES[profile]
    fleet = SimpleNamespace(config=config, store=SimpleNamespace(workers={}))
    status = VirtualWorker(fleet, config.workers()[0]).status_payload()["status"]
    devices = status["gpu_devices"]
    assert len(devices) == HOST_PRESETS[profile]["gpu_count"]
    assert {d["name"] for d in devices} == {template["name"]}
    assert {d["memory"]["total"] for d in devices} == {template["memory_gib"] * 1024**3}
    assert {d.get("compute_capability") for d in devices} == {
        template.get("compute_capability")
    }
    if template["vendor"] == "ascend":
        assert all(d["network"]["status"] == "up" for d in devices)


def test_second_container_port_layout():
    config, _ = config_for(NATIVE + [
        "--workers", "3", "--worker-port", "20600", "--worker-metrics-port", "20700",
        "--model-port-start", "44000",
    ])
    ports = describe(config)["ports"]
    assert ports == {"worker_api": "20600-20602", "metrics": "20700-20702",
                     "inference": "44000-44059", "control": 20599}
    config, _ = config_for(NATIVE + ["--worker-port", "20600", "--control-port", "20900"])
    assert config.network.control_port == 20900


def test_dual_die_cards_report_two_devices_per_card():
    """Atlas A3 / 910C: npu-smi reports each die separately, sharing one card index."""
    from types import SimpleNamespace

    from workersim.worker import VirtualWorker

    config, _ = config_for(NATIVE + ["--profile", "ascend-a3-64gb"])
    fleet = SimpleNamespace(config=config, store=SimpleNamespace(workers={}))
    devices = VirtualWorker(fleet, config.workers()[0]).status_payload()["status"]["gpu_devices"]
    assert len(devices) == 16
    assert [(d["device_index"], d["device_chip_index"]) for d in devices[:4]] == [
        (0, 0), (0, 1), (1, 0), (1, 1)
    ]
    assert len({d["device_index"] for d in devices}) == 8
    # The SoC name selects GPUStack's CANN "a3" variant; each die has its own RoCE NIC.
    assert devices[0]["arch_family"] == "Ascend910_9372"
    assert len({d["network"]["inet"] for d in devices}) == 16
    assert "dies_per_card" not in devices[0]
    with pytest.raises(ValueError, match="multiple of 2"):
        config_for(NATIVE + ["--profile", "ascend-a3-64gb", "--gpus-per-worker", "9"])
