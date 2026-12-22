from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
from conftest import execution_config

from workersim.client import APIError
from workersim.layout import port_requests
from workersim.pd_execution import load_pd_execution


@pytest.fixture
def instance():
    return {
        "id": 10,
        "model_id": 7,
        "model_name": "test-model",
        "pd_revision_id": 12,
        "role": "prefill",
        "gpu_indexes": [0, 1],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "role,backend,band",
    [
        ("prefill", "vLLM", ("kv_side_channel", 2)),
        ("decode", "vLLM", ("kv_side_channel", 1)),
        ("router", "vLLM Router", ("prometheus", 1)),
    ],
)
async def test_bound_role_uses_resolved_inputs(instance, role, backend, band):
    instance["role"] = role
    data = execution_config()
    data["spec"]["backend_parameters"] = ["--dp=64"]
    data["spec"]["roles"][0]["backend_parameters"] = ["--dp=16"]
    data["plan"]["mode_spec"]["roles"]["prefill"]["ports"] = [{"name": "stale"}]
    resolved = data["plan"]["roles"][role]
    resolved.update(backend_version="test-version", env={"TOKEN": "secret"}, run_command="secret")
    client = AsyncMock()
    client.request.return_value = deepcopy(data)

    model, catalog = await load_pd_execution(client, instance)

    client.request.assert_awaited_once_with("GET", "/model-instances/10/pd-execution-config")
    assert client.request.return_value == data
    assert (model["id"], model["name"]) == (7, "test-model")
    assert model["disaggregation"] == {"mode": "vllm-nixl"}
    assert model["backend"] == backend
    assert model["backend_version"] == "test-version"
    assert model["backend_parameters"] == resolved.get("backend_parameters", [])
    assert model["router"] == {"protocol": "two_hop", "membership_update": "dynamic"}
    assert "secret" not in repr((model, catalog))
    assert port_requests(instance, model, catalog) == [("_api", 1), band]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,backend,router,protocol,membership",
    [
        ("vllm-mooncake", "vLLM", "vLLM Router", "two_hop", "restart"),
        ("sglang-nixl", "SGLang", "sgl-router", "same_dispatch", "restart"),
        ("sglang-mooncake", "SGLang", "SGLang Model Gateway", "same_dispatch", "dynamic"),
    ],
)
async def test_connector_and_router_settings(instance, mode, backend, router, protocol, membership):
    data = execution_config()
    data["spec"]["disaggregation"]["mode"] = mode
    data["spec"]["roles"].append({"name": "router"})
    plan = data["plan"]
    plan.update(mode=mode, router=router)
    plan["mode_spec"].update(
        name=mode, router={"protocol": protocol, "membership_update": membership}
    )
    plan["roles"]["router"]["backend"] = router
    plan["roles"]["decode"].update(backend=backend, ports=[])
    plan["roles"]["prefill"].update(
        backend=backend,
        backend_parameters=[],
        env={"SGLANG_RUST_SERVER": "true"},
        ports=[{"name": "bootstrap"}],
    )
    client = AsyncMock()
    client.request.return_value = data
    model, catalog = await load_pd_execution(client, instance)
    assert model["router"]["membership_update"] == membership
    assert model["env"]["SGLANG_RUST_SERVER"] == "true"
    assert port_requests(instance, model, catalog) == [("_api", 1), ("bootstrap", 1)]


@pytest.mark.asyncio
async def test_accelerator_port_width_spans_members(instance):
    instance["distributed_servers"] = {"subordinate_workers": [{"gpu_indexes": [0, 1]}]}
    data = execution_config()
    plan = data["plan"]
    data["spec"]["disaggregation"]["mode"] = plan["mode"] = "vllm-ascend-mooncake"
    plan["mode_spec"]["name"] = plan["mode"]
    plan["roles"]["prefill"]["ports"] = [{"name": "kv_port", "count": "{{accelerator_count}}"}]
    client = AsyncMock()
    client.request.return_value = data
    model, catalog = await load_pd_execution(client, instance)
    assert ("kv_port", 4) in port_requests(instance, model, catalog)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("revision", 0),
        ("plan.schema_version", 2),
        ("plan.schema_version", True),
        ("plan.mode_spec.name", "secret"),
        ("plan.topology", "epd"),
        ("plan.mode_spec.router.protocol", "user_provided"),
        ("plan.mode_spec.router.membership_update", "manual"),
        ("plan.roles.router.backend", "MindIE-Motor"),
        ("spec.roles", [{"name": "prefill"}]),
        ("plan.roles.prefill.backend_parameters", ["secret", None]),
        ("plan.roles.prefill.env", "secret"),
        ("plan.roles.prefill.ports", [{"name": "_api"}]),
        ("plan.roles.prefill.ports", [{"name": "kv"}, {"name": "kv"}]),
        ("plan.roles.prefill.ports", [{"name": "kv", "scope": "role"}]),
        ("plan.roles.prefill.ports", [{"name": "kv", "count": "secret_data_parallel_size"}]),
        ("plan.roles.prefill.ports", [{"name": "kv", "count": 0}]),
        ("plan.roles.prefill.ports", [{"name": "kv", "count": 65536}]),
        ("plan.roles.prefill", None),
        ("plan", {}),
    ],
)
async def test_invalid_plan_fails_without_disclosing_settings(instance, field, value):
    data = execution_config()
    obj = data
    *path, key = field.split(".")
    for part in path:
        obj = obj[part]
    obj[key] = value
    client = AsyncMock()
    client.request.return_value = data
    with pytest.raises(ValueError, match="PD") as exc:
        await load_pd_execution(client, instance)
    assert "secret" not in str(exc.value)
    client.request.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 404, 409, 503])
async def test_http_failure_is_not_replaced_by_a_live_model(instance, status):
    client = AsyncMock()
    client.request.side_effect = APIError(status, "GET", "/model-instances/10/pd-execution-config")
    with pytest.raises(APIError) as exc:
        await load_pd_execution(client, instance)
    assert exc.value.status == status
    client.request.assert_awaited_once()


@pytest.mark.asyncio
async def test_malformed_response_is_redacted(instance):
    client = AsyncMock()
    client.request.side_effect = ValueError("secret")
    with pytest.raises(ValueError, match="^Invalid PD execution response$"):
        await load_pd_execution(client, instance)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [{"id": "../models"}, {"pd_revision_id": None}, {"role": None}])
async def test_invalid_binding_does_not_request_a_plan(instance, invalid):
    client = AsyncMock()
    with pytest.raises(ValueError, match="PD"):
        await load_pd_execution(client, instance | invalid)
    client.request.assert_not_awaited()
