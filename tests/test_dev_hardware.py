"""Dev hardware series use the same inventory and owner as the monitoring API."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from workersim import protocol_target
from workersim.metrics import node_families, render, render_raw
from workersim.worker import VirtualWorker


@pytest_asyncio.fixture
async def worker(config, monkeypatch):
    monkeypatch.setenv("WORKERSIM_GPUSTACK_DEV", "1")
    config.worker_groups[0].gpu_profile = "ascend-a3-64gb"
    fleet = SimpleNamespace(config=config, store=SimpleNamespace(workers={}))
    worker = VirtualWorker(fleet, config.workers()[0])
    worker.worker_id = 7
    worker.identity = {"worker_uuid": "registered-worker"}
    response = {"id": 7, "me": True, "owner_principal_id": 17}
    worker.client = SimpleNamespace(request=AsyncMock(return_value=response))
    await worker.refresh_hardware_identity()
    worker.status_payload = Mock(return_value=worker.status_payload())
    return worker


def samples(worker):
    hardware = {}
    for family in node_families(worker):
        for name, labels, value in family.samples:
            key = name.removeprefix("gpustack:worker_")
            if key.startswith(("host_", "filesystem_", "gpu_")):
                hardware.setdefault(key, []).append((labels, value))
    return hardware


def test_hardware_labels_and_values_match_the_reported_inventory(worker):
    status = worker.status_payload.return_value["status"]
    # Inventory position, logical device index and physical chip are independent.
    devices = status["gpu_devices"]
    devices[1]["index"] = 8
    devices.reverse()
    actual = samples(worker)
    worker.status_payload.assert_called_once_with()
    owner = {"worker_id": "7", "worker_uuid": "registered-worker", "owner_principal_id": "17"}
    disk = status["filesystem"][0]
    mount = owner | {"mountpoint": disk["mount_point"]}
    expected = {
        "host_cpu_utilization_percent": [(owner, status["cpu"]["utilization_rate"])],
        "host_memory_used_bytes": [(owner, status["memory"]["used"])],
        "host_memory_total_bytes": [(owner, status["memory"]["total"])],
        "filesystem_used_bytes": [(mount, disk["used"])],
        "filesystem_total_bytes": [(mount, disk["total"])],
        "filesystem_utilization_percent": [(mount, 100 * disk["used"] / disk["total"])],
    }
    for device in devices:
        labels = owner | {
            "gpu_uuid": device["uuid"],
            "gpu_chip_index": str(device["device_chip_index"]),
        }
        expected.setdefault("gpu_identity_info", []).append(
            (labels | {"gpu_index": str(device["index"])}, 1)
        )
        for key, value in (
            ("gpu_memory_used_bytes", device["memory"]["used"]),
            ("gpu_memory_total_bytes", device["memory"]["total"]),
            ("gpu_utilization_percent", device["core"]["utilization_rate"]),
            ("gpu_power_watts", device["power_used"]),
            ("gpu_temperature_celsius", device["temperature"]),
        ):
            expected.setdefault(key, []).append((labels, value))
    assert actual == expected
    text = render(worker)
    assert "# TYPE gpustack:worker_gpu_identity_info gauge" in text
    assert 'gpu_chip_index="1",gpu_index="8"' in text
    assert "gpustack:worker_node_gpu_info{" in text
    assert "gpustack:worker_gpu_" not in render_raw(worker)
    worker.client.request.assert_awaited_once_with("GET", "/workers/7", timeout=2)


@pytest.mark.asyncio
async def test_explicit_unowned_is_distinct_from_unknown_owner(worker):
    worker.client.request.return_value = {"id": 7, "me": True, "owner_principal_id": None}
    await worker.refresh_hardware_identity()
    text = render(worker)
    assert 'owner_principal_id=""' in text
    worker.client.request.return_value = {"id": 7, "me": True}
    await worker.refresh_hardware_identity()
    assert samples(worker) == {}
    assert "gpustack:worker_node_gram_used_bytes{" in render(worker)


def test_release_keeps_its_node_metrics_without_hardware_labels(worker, monkeypatch):
    monkeypatch.delenv("WORKERSIM_GPUSTACK_DEV")
    worker.target = protocol_target()
    text = render(worker)
    assert "\nworker_node_gpu_info{" in text
    assert "gpustack:worker_node_gpu_info{" not in text
    assert "gpustack:worker_node_gram_allocated_bytes{" in text
    assert "owner_principal_id=" not in text


def test_dev_reports_gpu_allocation_only_for_claimed_devices(worker):
    worker.instances[42] = {
        "worker_id": worker.worker_id,
        "computed_resource_claim": {"vram": {"1": 4096}},
    }
    rows = [
        line
        for line in render(worker).splitlines()
        if line.startswith("gpustack:worker_node_gram_allocated_bytes{")
    ]
    assert len(rows) == 1 and 'gpu_index="1"' in rows[0] and rows[0].endswith(" 4096")


@pytest.mark.parametrize(
    "changes, count",
    [
        ({"uuid": " unknown "}, 1),
        ({"uuid": ""}, 1),
        ({"index": None}, 1),
        ({"device_chip_index": -1}, 1),
        ({"index": 0}, 0),
        ({"uuid": "GPU-same", "device_chip_index": 0}, 0),
        ({"uuid": "GPU-same", "device_chip_index": 1}, 2),
    ],
)
def test_hardware_omits_unverified_gpu_identities(worker, changes, count):
    first, second = worker.status_payload.return_value["status"]["gpu_devices"]
    first["uuid"] = "GPU-same"
    second.update(changes)
    data = samples(worker)
    assert len(data.get("gpu_identity_info", [])) == count
    assert len(data.get("gpu_memory_used_bytes", [])) == count
    assert data["host_memory_used_bytes"]


def test_hardware_omits_ambiguous_mounts_and_invalid_sensors(worker):
    status = worker.status_payload.return_value["status"]
    status["filesystem"] *= 2
    status["cpu"]["utilization_rate"] = 101
    status["memory"]["used"] = None
    status["gpu_devices"][0]["uuid"] = "MIG-partition"
    other = status["gpu_devices"][1]
    other["core"]["utilization_rate"] = float("nan")
    other["power_used"] = -1
    other["temperature"] = float("inf")
    actual = samples(worker)
    assert set(actual) == {
        "host_memory_total_bytes",
        "gpu_identity_info",
        "gpu_memory_used_bytes",
        "gpu_memory_total_bytes",
    }
    assert len(actual["gpu_memory_total_bytes"]) == 2
