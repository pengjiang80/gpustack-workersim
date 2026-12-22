import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import quote

import aiohttp
import pytest
from aiohttp import web
from conftest import eventually

from workersim.fleet import Fleet
from workersim.http_server import engine_response
from workersim.layout import port_requests, preparation
from workersim.router import membership, registered_peers
from workersim.runtime import Record


def test_external_mooncake_only_expands_bootstrap_per_rank():
    instance = {
        "role": "prefill",
        "gpu_indexes": [0, 1, 2, 3],
        "distributed_servers": {"workloads": []},
    }
    model = {
        "backend": "vLLM",
        "backend_parameters": ["--data-parallel-external-lb", "--dp=2", "--tp=2"],
        "disaggregation": {"mode": "vllm-mooncake"},
    }
    ports = [
        {"name": "bootstrap", "count": 1},
        {"name": "control", "count": 1},
        {"name": "kv_port", "count": "{{accelerator_count}}"},
    ]
    catalog = [{"name": "vllm-mooncake", "roles": [{"name": "prefill", "ports": ports}]}]
    requests = dict(port_requests(instance, model, catalog))
    assert requests["bootstrap"] == 2
    assert requests["control"] == 1
    assert requests["kv_port"] == 4


def test_connector_width_must_fit_the_remaining_port_space():
    model = {"backend_parameters": ["--dp=2"], "disaggregation": {"mode": "vllm-nixl"}}
    ports = [{"name": "kv_side_channel", "count": "{{data_parallel_size}}"}]
    catalog = [{"name": "vllm-nixl", "roles": [{"name": "prefill", "ports": ports}]}]
    instance = {"role": "prefill"}
    assert preparation(instance, model, 65533, catalog)["ports"] == [65533, 65534, 65535]
    with pytest.raises(ValueError, match="port band width"):
        preparation(instance, model, 65534, catalog)


@pytest.fixture
def snapshot_router():
    common = {"model_id": 1, "group_id": "one", "worker_id": 5, "state": "running"}
    node = SimpleNamespace(ip="127.0.0.1", worker_id=5, online=True)
    prefill = Record(
        common
        | {
            "id": 10,
            "role": "prefill",
            "restart_count": 2,
            "last_restart_time": "2026-01-01T00:00:00Z",
            "named_ports": {"bootstrap": {"base": 9200, "count": 2}},
            "distributed_servers": {
                "workloads": [
                    {
                        "worker_id": 5,
                        "state": "running",
                        "dp_rank_placements": [
                            {"dp_rank": 0, "node_rank": 0, "api_port": 9000, "ready": True},
                            {"dp_rank": 1, "node_rank": 0, "api_port": 9001, "ready": True},
                        ],
                    }
                ]
            },
        },
        generation=2,
        phase="running",
    )
    decode = Record(common | {"id": 11, "role": "decode"}, 0, phase="running", port=9002)
    node.runtime = SimpleNamespace(records={10: prefill, 11: decode})
    node.fleet = SimpleNamespace(workers=[node])
    snapshot = [
        {
            "id": 10,
            "role": "prefill",
            "ip": node.ip,
            "port": 9001,
            "ports": {"bootstrap": 9201},
            "restart_count": 2,
            "last_restart_time": "2026-01-01T00:00:00+00:00",
        },
        {
            "id": 11,
            "role": "decode",
            "ip": node.ip,
            "port": 9002,
            "ports": {},
            "restart_count": 0,
            "last_restart_time": None,
        },
    ]
    return Record(
        common | {"id": 12, "role": "router", "router_peer_snapshot": snapshot},
        generation=0,
        model={"router": {"membership_update": "restart"}},
        worker=node,
    )


@pytest.mark.asyncio
async def test_static_router_serves_only_live_startup_peers(snapshot_router):
    router = snapshot_router
    request = SimpleNamespace(method="GET")
    response = await membership(request, router, "/workers")
    rows = json.loads(response.body)["workers"]
    assert {r["url"] for r in rows} == {"http://127.0.0.1:9001", "http://127.0.0.1:9002"}
    request = SimpleNamespace(
        method="POST", path="/v1/chat/completions", json=AsyncMock(return_value={})
    )
    with pytest.raises(web.HTTPMethodNotAllowed):
        await membership(request, router, "/workers")
    response = await engine_response(request, router.instance, record=router)
    assert response.status == 200 and json.loads(response.body)["simulated"]
    router.worker.runtime.records[10].instance["draining_since"] = "2026-01-02T00:00:00Z"
    with pytest.raises(web.HTTPServiceUnavailable):
        await engine_response(request, router.instance, record=router)


@pytest.mark.parametrize(
    "change",
    [
        {"id": 23},
        {"role": "decode"},
        {"ip": "127.0.0.2"},
        {"port": 9003},
        {"ports": {"bootstrap": 9200}},
        {"restart_count": 1},
        {"last_restart_time": "2025-01-01T00:00:00+00:00"},
    ],
)
def test_static_router_fences_stale_prefill(snapshot_router, change):
    snapshot_router.instance["router_peer_snapshot"][0].update(change)
    assert set(registered_peers(snapshot_router)) == {"http://127.0.0.1:9002"}


@pytest.mark.asyncio
async def test_dynamic_router_requires_registration_and_uses_rank_bootstrap(snapshot_router):
    router = snapshot_router
    router.model["router"]["membership_update"] = "dynamic"
    assert not registered_peers(router)
    body = {"url": "http://127.0.0.1:9001", "worker_type": "prefill", "bootstrap_port": 9200}
    request = SimpleNamespace(method="POST", json=AsyncMock(return_value=body))
    with pytest.raises(web.HTTPConflict):
        await membership(request, router, "/workers")
    body["bootstrap_port"] = 9201
    await membership(request, router, "/workers")
    assert registered_peers(router)[body["url"]]["bootstrap_port"] == 9201


@pytest.mark.asyncio
async def test_native_router_registry_readback_fencing_and_chat(config, control_plane, monkeypatch):
    monkeypatch.setenv("GPUSTACK_REGISTRATION_TOKEN", "registration-secret")
    fleet = Fleet(config)
    task = asyncio.create_task(fleet.run())
    try:
        await eventually(lambda: fleet.workers and fleet.workers[0].watch_connected)
        worker = fleet.workers[0]
        for key, role in enumerate(("prefill", "decode", "router"), 10):
            instance = await control_plane.assign(key=key)
            instance.update(role=role, group_id="one-generation")
            await control_plane.emit("UPDATED", instance)
        await eventually(lambda: len(worker.runtime.running_ids) == 3)
        records = worker.runtime.records
        base = f"http://127.0.0.1:{records[12].port}"
        async with aiohttp.ClientSession() as client:
            async with client.get(base + "/workers") as response:
                assert response.status == 200
                assert (await response.json())["workers"] == []
            async with client.post(base + "/v1/chat/completions", json={}) as response:
                assert response.status == 503
            urls = []
            for key, role in ((10, "prefill"), (11, "decode")):
                url = f"http://127.0.0.1:{records[key].port}"
                urls.append(url)
                async with client.post(
                    base + "/workers", json={"url": url, "worker_type": role}
                ) as response:
                    assert response.status == 200
            async with client.get(base + "/workers") as response:
                rows = (await response.json())["workers"]
                assert {row["url"] for row in rows} == set(urls)
                assert {row["worker_type"] for row in rows} == {"prefill", "decode"}
            async with client.post(base + "/v1/chat/completions", json={}) as response:
                body = await response.json()
                assert response.status == 200 and body["simulated"]
                assert isinstance(body["created"], int)
            # Unallocated and cross-group URLs may not be invented by the simulator.
            async with client.post(
                base + "/workers",
                json={"url": "http://outside.invalid:9", "worker_type": "prefill"},
            ) as response:
                assert response.status == 409
            # A fresh engine at the same URL cannot use a previous epoch's registration.
            records[10].generation += 1
            async with client.post(base + "/v1/chat/completions", json={}) as response:
                assert response.status == 503
            async with client.delete(base + "/workers/" + quote(urls[0], safe="")) as response:
                assert response.status == 200
            async with client.get(base + "/workers") as response:
                assert len((await response.json())["workers"]) == 1
    finally:
        fleet.stop.set()
        await task
