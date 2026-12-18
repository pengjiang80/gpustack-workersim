"""Exercise the Worker boundary without importing GPUStack or launching containers."""

import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import quote

import aiohttp
import pytest

from workersim.config import Config
from workersim.native_engine import _fleet_port, install


def test_moved_peer_can_keep_its_published_port_but_cannot_escape_the_fleet():
    cfg = Config()
    cfg.network.instance_port_stride = 40
    cfg.validate()
    assert _fleet_port(cfg, 0, 40041)
    assert _fleet_port(cfg, 1, 40001)
    for port in (40020, 40039, 40060, 20099, 20100, 21100, None, 0, 65536, "40001"):
        assert not _fleet_port(cfg, 0, port)
    cfg.network.worker_ip_cidr = "127.252.0.0/24"
    assert not _fleet_port(cfg, 0, 40041)


class Instance(SimpleNamespace):
    def model_dump(self, mode):
        assert mode == "json"
        return vars(self).copy()


@pytest.fixture
def launch(monkeypatch, unused_tcp_port_factory):
    config = Config()
    config.simulation.startup_seconds = 0
    config.worker_groups[0].count = 9
    specs = config.workers()
    ports = [unused_tcp_port_factory() for _ in specs]
    metrics = unused_tcp_port_factory()
    config.network.instance_ports_for_slot = lambda slot: (
        min(ports[slot], metrics),
        max(ports[slot], metrics),
    )
    instances, runtimes = {}, []
    cache = SimpleNamespace(
        get_cached=instances.get,
        _list_from_cache=lambda params: SimpleNamespace(items=list(instances.values())),
    )

    def provision(slot, role=None):
        class Manager:
            @staticmethod
            def _serve_model_instance():
                pytest.fail("A real launcher should never run")

        sm = SimpleNamespace(
            ServeManager=Manager,
            WorkloadStatus=SimpleNamespace,
            WorkloadStatusStateEnum=SimpleNamespace(RUNNING="running", INITIALIZING="initializing"),
            multiprocessing=SimpleNamespace(Pipe=None),
        )
        worker = SimpleNamespace(
            serve_manager=sm,
            workload_cleaner=SimpleNamespace(),
            benchmark_manager=SimpleNamespace(),
            cache_service_manager=SimpleNamespace(),
        )
        monkeypatch.setitem(sys.modules, "gpustack.worker", worker)
        ctx = SimpleNamespace(
            config=config,
            spec=specs[slot],
            ip="127.0.0.1",
            engines={},
            worker=SimpleNamespace(clientset=lambda: SimpleNamespace(model_instances=cache)),
        )
        runtime = install(ctx)
        runtimes.append(runtime)
        mi = Instance(
            id=slot + 1,
            name=f"test-{slot}",
            created_at="2000-01-01T00:00:00Z",
            model_name="test",
            model_id=5,
            worker_id=slot + 10,
            worker_name=ctx.spec.name,
            worker_ip=ctx.ip,
            spans_workers=False,
            restart_count=0,
            role=role,
            group_id="g1" if role else None,
            port=ports[slot],
            ports=[ports[slot]],
            backend="vLLM",
            named_ports={"prometheus": {"base": metrics}} if role == "router" else {},
            state="scheduled",
            draining_since=None,
            gpu_indexes=list(range(8)),
        )
        instances[mi.id] = mi
        process = sm.multiprocessing.Process(
            target=Manager._serve_model_instance,
            args=(mi, "vLLM", {}, "logs", None, mi.worker_id, None, None),
        )
        process.start()
        assert not process.is_alive()
        assert mi.state == "scheduled"  # Reporting stays with the real manager.
        return mi, sm, f"http://{ctx.ip}:{mi.port}"

    yield provision
    for runtime in runtimes:
        runtime.close()
        assert not runtime.engines
        assert not runtime.thread.is_alive()


def test_non_model_workloads_cannot_reach_the_host_runtime(launch):
    mi, sm, _ = launch(0)
    worker = sys.modules["gpustack.worker"]
    with pytest.raises(ValueError, match="cannot launch"):
        worker.benchmark_manager.multiprocessing.Process(target=None, args=())
    with pytest.raises(ValueError, match="cannot launch"):
        worker.cache_service_manager.run_provisioning(None, None)
    for manager in (worker.benchmark_manager, worker.cache_service_manager):
        assert manager.get_workload(mi.name) is None
        manager.delete_workload(mi.name)
        assert sm.get_workload(mi.name) is not None


def test_native_orphan_cleaner_shares_the_local_workload_lifecycle(launch):
    before = datetime.now(timezone.utc)
    mi, sm, _ = launch(0)
    cleaner = sys.modules["gpustack.worker"].workload_cleaner
    (workload,) = cleaner.list_workloads()
    assert workload.name == mi.name
    assert before <= datetime.fromisoformat(workload.created_at) <= datetime.now(timezone.utc)
    mi.state = "starting"
    assert sm.get_workload(mi.name).created_at == workload.created_at
    assert cleaner.list_workloads()[0].state == "running"
    cleaner.delete_workload(mi.name)
    assert not sm.list_workloads() and not cleaner.list_workloads()


@pytest.mark.asyncio
async def test_native_waits_for_matching_generation_then_serves_real_http(launch):
    mi, sm, url = launch(0)
    async with aiohttp.ClientSession() as http:
        for state in ("initializing", "downloading", "starting"):
            mi.state = state
            if state == "starting":
                mi.restart_count = 1
            assert sm.get_workload(mi.name).state == "initializing"
            async with http.get(url + "/health") as r:
                assert r.status == 503
        mi.restart_count = 0
        assert sm.get_workload(mi.name).state == "running"
        assert mi.state == "starting"
        assert sm.list_workloads()[0].labels["gpustack.ai/model-instance-id"] == str(mi.id)
        async with http.get(url + "/health") as r:
            assert r.status == 200
        async with http.get(url + "/v1/models") as r:
            assert (await r.json())["data"][0]["id"] == "test"
        async with http.get(url + "/metrics") as r:
            assert "vllm:" in await r.text()
        async with http.post(url + "/v1/chat/completions", json={"stream": True}) as r:
            assert "data: [DONE]" in await r.text()
        sm.delete_workload(mi.name)
        assert not sm.list_workloads()
        with pytest.raises(aiohttp.ClientConnectionError):
            await http.get(url + "/health")


@pytest.mark.asyncio
async def test_native_router_only_admits_local_live_matching_peers(launch):
    peers = []
    for slot, role in enumerate(["prefill"] * 5 + ["decode"] * 3 + ["router"]):
        mi, sm, url = launch(slot, role)
        mi.state = "starting"
        assert sm.get_workload(mi.name).state == "running"
        mi.state = "running"
        peers.append((mi, sm, url))
    router, _, base = peers.pop()
    registry = base + "/workers"
    chat = base + "/v1/chat/completions"
    async with aiohttp.ClientSession() as http:
        async with http.post(chat, json={}) as r:
            assert r.status == 503
        for bad in ("http://outside.invalid:80", base, peers[0][2] + "/not-a-peer"):
            async with http.post(registry, json={"worker_type": "prefill", "url": bad}) as r:
                assert r.status == 409
        for instance, _, url in peers:
            async with http.post(registry, json={"worker_type": instance.role, "url": url}) as r:
                assert r.status == 200
        async with http.get(registry) as r:
            assert (await r.json())["total"] == 8
        async with http.post(chat, json={}) as r:
            assert (await r.json())["simulated"]
        metrics = router.named_ports["prometheus"]["base"]
        async with http.get(f"http://127.0.0.1:{metrics}/metrics") as r:
            assert r.status == 200 and await r.text()
        # Lost endpoint, wrong generation and a different PD group all fail closed.
        peers[5][1].delete_workload(peers[5][0].name)
        peers[6][0].restart_count += 1
        peers[7][0].group_id = "another-group"
        async with http.post(chat, json={}) as r:
            assert r.status == 503
        async with http.delete(registry + "/" + quote(peers[0][2], safe="")) as r:
            assert r.status == 200
        async with http.get(registry) as r:
            assert (await r.json())["total"] == 7
