"""Server-normalized dev runtime metrics, without a running GPUStack service."""

import pytest

from workersim.model_metrics import SyntheticTraffic, engine_families, router_families
from workersim.runtime_metrics import RuntimeMetricsAggregator


@pytest.fixture
def traffic(monkeypatch):
    monkeypatch.setenv("WORKERSIM_GPUSTACK_DEV", "1")
    return SyntheticTraffic(3, 2, started=0)


def _engine(traffic, runtime, role, mode=None):
    families = engine_families(traffic, runtime, {}, role=role, pd_mode=mode, now=60)
    assert not any("external_prefix_cache" in family.name for family in families)
    return {family.name: family for family in families}


@pytest.mark.parametrize("role", [None, "prefill", "decode"])
def test_vllm_prompt_token_sources(traffic, role):
    families = _engine(traffic, "vLLM", role)
    split = {
        labels["source"]: value
        for _, labels, value in families["vllm:prompt_tokens_by_source"].samples
    }
    assert sum(split.values()) == families["vllm:prompt_tokens"].samples[0][-1]
    assert split["local_cache_hit"] == families["vllm:prompt_tokens_cached"].samples[0][-1]
    if role == "decode":
        assert split["local_compute"] == 0 and split["external_kv_transfer"] > 0
    else:
        assert split["local_compute"] > 0 and "external_kv_transfer" not in split


@pytest.mark.parametrize("mode", ["vllm-nixl", "vllm-mooncake", "vllm-ascend-mooncake"])
def test_vllm_connector_ownership(traffic, mode):
    prefill = _engine(traffic, "vLLM", "prefill", mode)
    decode = _engine(traffic, "vLLM", "decode", mode)
    for connector in ("nixl", "mooncake"):
        prefix = f"vllm:{connector}_"
        if mode != f"vllm-{connector}":
            assert not any(key.startswith(prefix) for key in prefill | decode)
            continue
        assert prefix + "num_kv_expired_reqs" in prefill
        assert prefix + "num_kv_expired_reqs" not in decode
        assert prefix + "bytes_transferred" not in prefill
        assert prefix + "bytes_transferred" in decode
        assert (prefix + "post_time_seconds" in decode) == (connector == "nixl")


@pytest.mark.parametrize("mode", ["sglang-mooncake", "sglang-nixl"])
def test_sglang_connector_ownership(traffic, mode):
    decode = _engine(traffic, "SGLang", "decode", mode)
    prefill = _engine(traffic, "SGLang", "prefill", mode)
    assert {key for key in decode if key.startswith("sglang:kv_transfer_")} == {
        "sglang:kv_transfer_alloc_ms",
        "sglang:kv_transfer_bootstrap_ms",
    }
    assert "sglang:num_prefill_bootstrap_queue_reqs" in prefill
    if mode == "sglang-mooncake":
        assert not any(key.startswith("sglang:kv_transfer_") for key in prefill)
    else:
        assert "sglang:kv_transfer_total_mb" in prefill
        assert "sglang:kv_transfer_latency_ms" in prefill


@pytest.mark.parametrize(
    "role,mode,expected",
    [
        (None, None, "gpustack:time_per_output_token_seconds"),
        ("decode", "sglang-nixl", "gpustack:time_per_output_token_seconds"),
        ("prefill", "sglang-nixl", "gpustack:pd_kv_transfer_bandwidth_bytes_per_second"),
        ("prefill", "sglang-mooncake", None),
    ],
)
def test_sglang_dev_histograms(traffic, role, mode, expected):
    # Subset of the dev Server's /metrics/config response.
    config = {
        "gpustack_metrics": {
            "gpustack:time_per_output_token_seconds": {"type": "Histogram"},
            "gpustack:pd_kv_transfer_bandwidth_bytes_per_second": {"type": "Histogram"},
        },
        "runtime_mapping": {
            "SGLang": {
                "*": {
                    "sglang:request_time_per_output_token_seconds": (
                        "gpustack:time_per_output_token_seconds"
                    ),
                    "sglang:kv_transfer_speed_gb_s": {
                        "name": "gpustack:pd_kv_transfer_bandwidth_bytes_per_second",
                        "scale": 1073741824,
                    },
                }
            }
        },
    }
    families = _engine(traffic, "SGLang", role, mode)
    aggregate = RuntimeMetricsAggregator(None)
    unified = {}
    for family in families.values():
        aggregate.process_family(family, {}, "SGLang", "0.5.23", config, unified, {})
    if not expected:
        assert not unified
        return
    assert set(unified) == {expected}
    samples = unified[expected].samples
    counts = {name: value for name, _, value in samples}
    assert counts[expected + "_count"] == traffic.values(60)[0]
    total = counts[expected + "_sum"]
    if role == "prefill":
        assert total / counts[expected + "_count"] == 25 * 1024**2
        assert float(samples[0][1]["le"]) == 1024**2
    else:
        e2e = families["sglang:e2e_request_latency_seconds"].samples[-1][-1]
        ttft = families["sglang:time_to_first_token_seconds"].samples[-1][-1]
        assert total == pytest.approx((e2e - ttft) / (traffic.output - 1))


@pytest.mark.parametrize("runtime", ["vLLM", "SGLang"])
def test_pd_router_dispatches_each_request_once_per_role(traffic, runtime):
    peers = [
        {"worker_type": role, "worker": f"10.0.0.{i}:8000"}
        for i, role in enumerate(("prefill", "decode", "decode", "prefill"), 1)
    ]
    previous = {}
    for now, n in [(60, 3), (61, 4), (90, 4)]:
        requests = traffic.values(now)[0]
        families = router_families(traffic, runtime, {}, peers[:n], now=now)
        for role in ("prefill", "decode"):
            if runtime == "SGLang":
                name = "smg_worker_selection"
            else:
                name = f"vllm_router_pd_{role}_requests"
            family = next(f for f in families if f.name == name)
            samples = {
                labels.get("worker", role): value
                for _, labels, value in family.samples
                if labels.get("worker_type", role) == role
            }
            assert sum(samples.values()) == requests
            for key, value in samples.items():
                assert value >= previous.get(key, 0)
                previous[key] = value


def test_release_keeps_its_metric_families(monkeypatch):
    monkeypatch.delenv("WORKERSIM_GPUSTACK_DEV", raising=False)
    traffic = SyntheticTraffic(3, 2, started=0)
    assert "vllm:prompt_tokens_by_source" not in _engine(traffic, "vLLM", "decode")
    assert "sglang:kv_transfer_speed_gb_s" not in _engine(traffic, "SGLang", "prefill")
    assert "sglang:request_time_per_output_token_seconds" not in _engine(traffic, "SGLang", None)
