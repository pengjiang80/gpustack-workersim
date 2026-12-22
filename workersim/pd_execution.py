"""Read the immutable PD launch settings visible to one assigned Worker."""

import re

from workersim import PD_EXECUTION_SCHEMA_VERSION
from workersim.client import Client

_ENGINES = {
    "vllm-nixl": "vLLM",
    "vllm-mooncake": "vLLM",
    "vllm-ascend-mooncake": "vLLM",
    "sglang-nixl": "SGLang",
    "sglang-mooncake": "SGLang",
}
_ROUTERS = {
    ("vLLM", "vLLM Router", "two_hop", "dynamic"),
    ("vLLM", "vLLM Router", "two_hop", "restart"),
    ("SGLang", "SGLang Model Gateway", "same_dispatch", "dynamic"),
    ("SGLang", "sgl-router", "same_dispatch", "restart"),
}


def _positive_int(value):
    return type(value) is int and value > 0


def _router_settings(spec, plan):
    mode = plan["mode"]
    recipe = plan["mode_spec"]
    disaggregation = spec["disaggregation"]
    if mode != disaggregation["mode"] or mode != recipe["name"] or mode not in _ENGINES:
        raise ValueError("Unsupported or inconsistent PD execution mode")
    if plan["topology"] != "pd" or disaggregation.get("topology") not in (None, "pd"):
        raise ValueError("WorkerSim supports prefill/decode PD execution only")

    # A managed Router can be implicit in the authored spec, but the resolved
    # plan must always include its own executable and port declarations.
    roles = plan["roles"]
    names = [item["name"] for item in spec["roles"]]
    if (
        set(roles) != {"prefill", "decode", "router"}
        or len(names) != len(set(names))
        or set(names) | {"router"} != set(roles)
        or any(roles[name]["backend"] != _ENGINES[mode] for name in ("prefill", "decode"))
    ):
        raise ValueError("Inconsistent PD execution roles")
    router = recipe["router"]
    protocol = router["protocol"]
    membership = router["membership_update"]
    if (
        roles["router"]["backend"] != plan["router"]
        or (_ENGINES[mode], plan["router"], protocol, membership) not in _ROUTERS
        or router.get("adapter") is not None
    ):
        raise ValueError("Unsupported PD Router protocol")
    return {"protocol": protocol, "membership_update": membership}


def _ports(declarations):
    """Accept only instance-local names and widths understood by layout.port_requests."""
    if not isinstance(declarations, list):
        raise ValueError("Invalid PD port declarations")
    ports = []
    names = set()
    for port in declarations:
        name = port["name"]
        count = port.get("count", 1)
        if port.get("scope", "instance") != "instance":
            raise ValueError("Only instance-scoped PD ports are supported")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name) or name in names:
            raise ValueError("Invalid or duplicate PD port name")
        if not (_positive_int(count) and count <= 65535) and count not in (
            "{{data_parallel_size}}",
            "{{accelerator_count}}",
        ):
            raise ValueError("Unsupported PD port width")
        names.add(name)
        ports.append({"name": name, "count": count})
    return ports


def _project(config, instance):
    spec, plan = config["spec"], config["plan"]
    # Revision numbers are per model. The instance binding is a database row ID.
    if not _positive_int(config["revision"]):
        raise ValueError("Invalid PD execution revision")
    schema = plan["schema_version"]
    if not _positive_int(schema) or schema != PD_EXECUTION_SCHEMA_VERSION:
        raise ValueError("Unsupported PD execution schema version")
    router = _router_settings(spec, plan)
    role = instance["role"]
    resolved = plan["roles"][role]
    parameters = resolved.get("backend_parameters", [])
    env = resolved.get("env", {})
    version = resolved.get("backend_version")
    if version is not None and not isinstance(version, str):
        raise ValueError("Invalid PD backend version")
    if not isinstance(parameters, list) or not all(isinstance(p, str) for p in parameters):
        raise ValueError("Invalid PD backend parameters")
    if not isinstance(env, dict) or not all(isinstance(v, str) for v in env.values()):
        raise ValueError("Invalid PD environment")

    # The simulator only needs one environment switch. Other variables and
    # launch commands may contain credentials and stay out of the record.
    model = {
        "id": instance["model_id"],
        "name": instance.get("model_name"),
        "backend": resolved["backend"],
        "backend_version": version,
        "backend_parameters": list(parameters),
        "env": {k: v for k, v in env.items() if k == "SGLANG_RUST_SERVER"},
        "disaggregation": dict(spec["disaggregation"]),
        "router": router,
    }
    ports = _ports(resolved["ports"])
    catalog = {"name": plan["mode"]}
    if role == "router":
        catalog["router"] = {"ports": ports}
    else:
        catalog["roles"] = [{"name": role, "ports": ports}]
    return model, [catalog]


async def load_pd_execution(client: Client, instance: dict) -> tuple[dict, list]:
    """Load a bound member's model and port catalog, propagating HTTP errors."""
    if not all(_positive_int(instance.get(k)) for k in ("id", "model_id", "pd_revision_id")):
        raise ValueError("Invalid PD execution binding")
    if instance.get("role") not in ("prefill", "decode", "router"):
        raise ValueError("Unsupported PD execution role")
    try:
        config = await client.request(
            "GET", f"/model-instances/{instance['id']}/pd-execution-config"
        )
    except ValueError:
        raise ValueError("Invalid PD execution response") from None
    try:
        return _project(config, instance)
    except (KeyError, TypeError, AttributeError):
        raise ValueError("Malformed PD execution configuration") from None
