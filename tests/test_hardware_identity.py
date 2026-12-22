from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from workersim.client import APIError
from workersim.worker import HARDWARE_IDENTITY_TTL_SECONDS, VirtualWorker

SELF = {"id": 3, "me": True, "owner_principal_id": 17}


@pytest.fixture
def worker(config, monkeypatch):
    monkeypatch.setenv("WORKERSIM_GPUSTACK_DEV", "1")
    fleet = SimpleNamespace(config=config, store=SimpleNamespace(workers={}))
    w = VirtualWorker(fleet, config.workers()[0])
    w.worker_id = 3
    w.identity = {"worker_uuid": "registered-uuid"}
    w.client = SimpleNamespace(request=AsyncMock(return_value=SELF))
    return w


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError(), APIError(503, "GET", "/workers/3")])
async def test_network_error_does_not_extend_identity_ttl(worker, monkeypatch, failure):
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr("workersim.worker.time", clock)
    now = 100
    await worker.refresh_hardware_identity()
    now += HARDWARE_IDENTITY_TTL_SECONDS - 1
    worker.client.request.side_effect = failure
    await worker.refresh_hardware_identity()
    assert worker.hardware_identity()["owner_principal_id"] == "17"
    now += 1
    assert worker.hardware_identity() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    SELF | {"id": 2}, SELF | {"me": False}, {"id": 3, "me": True},
    SELF | {"owner_principal_id": True}, SELF | {"owner_principal_id": 0},
    SELF | {"owner_principal_id": "17"}, None, APIError(403, "GET", "/workers/3"),
])
async def test_unverified_owner_invalidates_cache_immediately(worker, reply):
    await worker.refresh_hardware_identity()
    assert worker.hardware_identity()
    if isinstance(reply, Exception):
        worker.client.request.side_effect = reply
    else:
        worker.client.request.return_value = reply
    await worker.refresh_hardware_identity()
    assert worker.hardware_identity() is None


@pytest.mark.asyncio
async def test_owner_follows_self_and_cannot_cross_registrations(worker):
    assert worker.hardware_identity() is None
    await worker.refresh_hardware_identity()
    worker.client.request.return_value = SELF | {"owner_principal_id": 18}
    await worker.refresh_hardware_identity()
    assert worker.hardware_identity() == {
        "worker_id": "3", "worker_uuid": "registered-uuid", "owner_principal_id": "18",
    }
    worker.identity["worker_uuid"] = "new-uuid"
    assert worker.hardware_identity() is None

    async def change_registration(*args, **kwargs):
        worker.worker_id = 4
        return SELF

    worker.client.request.side_effect = change_registration
    await worker.refresh_hardware_identity()
    assert worker.hardware_identity() is None
