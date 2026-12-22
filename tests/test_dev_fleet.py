import asyncio

import aiohttp
import pytest
from conftest import eventually, execution_config

from workersim.fleet import Fleet

DEV_VERSION = {"version": "v0.0.0", "git_commit": "63be4bf"}


@pytest.fixture
def dev_server(control_plane, monkeypatch):
    monkeypatch.setenv("WORKERSIM_GPUSTACK_DEV", "1")
    monkeypatch.setenv("GPUSTACK_REGISTRATION_TOKEN", "registration-secret")
    control_plane.server_version = DEV_VERSION["version"]
    control_plane.server_commit = DEV_VERSION["git_commit"]
    return control_plane


async def check_pd_endpoints(session, instances):
    urls = {}
    for key, name, width in [
        (10, "kv_side_channel", 2),
        (11, "kv_side_channel", 1),
        (12, "prometheus", 1),
    ]:
        instance = instances[key]
        assert instance["state"] == "running"
        band = instance["named_ports"][name]
        assert band["count"] == width
        ports = list(range(band["base"], band["base"] + width))
        assert instance["ports"] == [instance["port"], *ports]
        url = f"http://127.0.0.1:{instance['port']}"
        urls[instance["role"]] = url
        async with session.get(url + "/health") as response:
            assert response.status == 200

    router = urls["router"]
    for role in ("prefill", "decode"):
        peer = {"url": urls[role], "worker_type": role, "model_id": "smoke"}
        async with session.post(router + "/workers", json=peer) as response:
            assert response.status == 200
    async with session.post(router + "/v1/chat/completions", json={}) as response:
        assert response.status == 200
        assert (await response.json())["simulated"]


async def run_pd_fleet(config, control_plane):
    fleet = Fleet(config)
    # Only the execution plan contains the connector bands for this revision.
    fleet.pd_catalog = []
    task = asyncio.create_task(fleet.run())
    try:
        await eventually(lambda: 1 in control_plane.statuses)
        registration = control_plane.workers[1]
        assert registration["worker_version"] == DEV_VERSION["version"]
        assert registration["status"]["pd_execution_versions"] == [1]
        assert control_plane.statuses[1]["status"]["pd_execution_versions"] == [1]
        await eventually(lambda: fleet.workers[0].runtime.running_ids == {10, 11, 12})
        for key in control_plane.instances:
            path = f"/v2/model-instances/{key}/pd-execution-config"
            assert (1, "GET", path) in control_plane.requests
        async with aiohttp.ClientSession() as session:
            async with session.get(f"http://127.0.0.1:{registration['port']}/version") as response:
                assert await response.json() == DEV_VERSION
            await check_pd_endpoints(session, control_plane.instances)
        return {key: tuple(item["ports"]) for key, item in control_plane.instances.items()}
    finally:
        fleet.stop.set()
        await task


@pytest.mark.asyncio
async def test_dev_worker_launches_and_restores_bound_pd_members(config, dev_server):
    dev_server.pd_execution_configs[12] = execution_config()
    config.worker_groups[0].gpu_count = 3
    for key, role, devices in [(10, "prefill", [0, 1]), (11, "decode", [2]), (12, "router", [])]:
        instance = await dev_server.assign(key=key)
        instance.update(role=role, group_id="1-pd", pd_revision_id=12, gpu_indexes=devices)
        instance["computed_resource_claim"]["vram"] = {str(i): 8 * 1024**3 for i in devices}

    ports = await run_pd_fleet(config, dev_server)
    for key in dev_server.instances:
        assert (1, "PUT", f"/v2/model-instances/{key}") in dev_server.requests

    # The restored Worker must fetch the plan again and serve the same published endpoints.
    dev_server.requests.clear()
    dev_server.statuses.clear()
    assert await run_pd_fleet(config, dev_server) == ports
    assert len(dev_server.workers) == 1


@pytest.mark.asyncio
async def test_unavailable_pd_revision_never_launches_from_live_model(config, dev_server):
    instance = await dev_server.assign()
    instance.update(role="decode", group_id="1-pd", pd_revision_id=12)
    fleet = Fleet(config)
    task = asyncio.create_task(fleet.run())
    try:
        await eventually(lambda: fleet.workers and fleet.workers[0].stale_reports)
        assert (1, "GET", "/v2/model-instances/10/pd-execution-config") in dev_server.requests
        assert instance["state"] == "scheduled"
        assert instance["port"] is None
        assert not fleet.ports
        assert not fleet.workers[0].runtime.running_ids
    finally:
        fleet.stop.set()
        await task
