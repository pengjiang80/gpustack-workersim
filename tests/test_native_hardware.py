import socket
from types import SimpleNamespace
from uuid import uuid4

import pytest

from workersim.config import GIB, Config, WorkerGroup
from workersim.hardware import NVIDIA_CLIQUE_KEY
from workersim.native_hardware import _ProfileDetector, install


def test_local_engine_telemetry_follows_running_claims():
    config = Config()
    context = SimpleNamespace(config=config, spec=config.workers()[0], worker=None, engines={})
    detector = _ProfileDetector(context)
    idle = detector.sample()["gpu_devices"]
    context.worker = SimpleNamespace(worker_id=lambda: 42)
    context.engines["remote-primary"] = SimpleNamespace(
        phase="running",
        instance={
            "id": 1,
            "worker_id": 7,
            "computed_resource_claim": {"vram": {"0": 4 * GIB}},
            "distributed_servers": {
                "subordinate_workers": [
                    {"worker_id": 42, "computed_resource_claim": {"vram": {"1": 8 * GIB}}}
                ]
            },
        },
    )
    active = detector.sample()["gpu_devices"]
    assert active[0]["memory"]["used"] == idle[0]["memory"]["used"]
    assert active[1]["memory"]["used"] > idle[1]["memory"]["used"]
    assert "allocated" not in active[1]["memory"]
    context.engines["remote-primary"].phase = "stopped"
    assert detector.sample()["gpu_devices"][1]["memory"]["used"] == idle[1]["memory"]["used"]


@pytest.mark.asyncio
async def test_native_registration_and_status_on_shared_ip(tmp_path, monkeypatch):
    pytest.importorskip("gpustack")
    from gpustack.config import Config as NativeConfig
    from gpustack.detectors import detector_factory
    from gpustack.utils.uuid import get_legacy_uuid
    from gpustack.worker import Worker, collector, worker_manager

    def unexpected_probe():
        pytest.fail("native Worker attempted to probe the host")

    monkeypatch.setattr(detector_factory, "Runtime", unexpected_probe)
    monkeypatch.setattr(detector_factory, "Fastfetch", unexpected_probe)
    registrations, reports = [], []

    async def register(client, request):
        registrations.append(request)
        return SimpleNamespace(
            name=request.name,
            worker_uuid=str(uuid4()),
            id=len(registrations),
            token="test-worker-token",
            worker_config=None,
        )

    monkeypatch.setattr(worker_manager.WorkerRegistrationClient, "create_async", register)
    monkeypatch.setattr(worker_manager.WorkerStatusClient, "create", lambda _, r: reports.append(r))
    config = Config(
        worker_groups=[
            WorkerGroup(
                name_prefix="h200",
                gpu_profile="h20-141gb",
                gpu_name="NVIDIA H200",
                count=2,
                gpu_count=8,
                nvlink_domain_workers=2,
                kv_transfer_ifname="ib0",
            )
        ]
    )
    original_hostname = socket.gethostname()
    for spec in config.workers():
        context = SimpleNamespace(config=config, spec=spec, worker=None, engines={})
        with monkeypatch.context() as patch:
            # Each installation normally lives in a separate Worker process.
            patch.setattr(collector, "DetectorFactory", collector.DetectorFactory)
            patch.setattr(collector, "socket", collector.socket)
            install(context)
            cfg = NativeConfig(
                server_url="http://127.0.0.1:8080",
                token="test-cluster-token",
                data_dir=str(tmp_path / spec.name),
                worker_name=spec.name,
                worker_ip="172.17.0.1",
                worker_ifname="eth0",
                worker_port=20100 + spec.slot,
                worker_metrics_port=21100 + spec.slot,
                kv_transfer_ifname=spec.group.kv_transfer_ifname,
                system_reserved={"ram": 2, "vram": 1},
            )
            context.worker = Worker(cfg)
            manager = context.worker._worker_manager
            await manager.register_with_server()
            manager.sync_worker_status()
            assert socket.gethostname() == original_hostname
            assert registrations[-1].status.gpu_devices is None
            assert registrations[-1].worker_uuid == ""
            assert registrations[-1].name == reports[-1].hostname == spec.name
            assert reports[-1].worker_uuid == get_legacy_uuid(cfg.data_dir)
            assert reports[-1].machine_id is None
            assert reports[-1].state_message is None
            assert reports[-1].system_reserved.vram == GIB
            hardware = reports[-1].status
            assert hardware.cpu.total == spec.group.cpu_cores
            assert hardware.memory.total == spec.group.memory_gib * GIB
            assert hardware.kv_transfer_ifname == "ib0"
            assert len(hardware.gpu_devices) == 8
            for device in hardware.gpu_devices:
                assert (device.name, device.memory.total) == ("NVIDIA H200", 141 * GIB)
                assert device.compute_capability == "9.0"
                assert (
                    hardware.topology_facts[NVIDIA_CLIQUE_KEY]
                    == device.topology_hints[NVIDIA_CLIQUE_KEY]
                )
    assert len({r.worker_uuid for r in reports}) == 2
    assert len({(r.ip, r.port) for r in reports}) == 2
    assert len({d.uuid for r in reports for d in r.status.gpu_devices}) == 16
