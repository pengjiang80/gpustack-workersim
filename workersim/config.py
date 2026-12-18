"""Explicit, validated fleet configuration. Credentials are resolved only at run time."""

from dataclasses import dataclass, field, fields
from ipaddress import IPv4Network, ip_network
from pathlib import Path
from urllib.parse import urlparse

import yaml

GIB = 1024**3
MAX_WORKERS = 1000
GPU_ATTRIBUTE_OVERRIDES = ("compute_capability", "arch_family", "driver_version", "runtime_version")
# Device templates. Names follow NVML / npu-smi; power and core counts are synthetic
# envelopes for monitoring, not vendor specifications.
PROFILES = {
    "ascend-910b4-64gb": {
        "name": "Ascend 910B4",
        "vendor": "ascend",
        "type": "cann",
        "memory_gib": 64,
        "arch_family": "Ascend910B4",
        # Synthetic envelope, not a claim about physical board or core specifications.
        "power": 300,
        "core_count": 0,
        "driver_version": "24.1.0",
        "runtime_version": "8.0",
    },
    "b300-288gb": {
        "name": "NVIDIA B300",
        "vendor": "NVIDIA",
        "type": "cuda",
        "memory_gib": 288,
        "compute_capability": "10.3",
        "arch_family": "Blackwell",
        # Synthetic power envelope; zero means no physical core inventory is asserted.
        "power": 1100,
        "core_count": 0,
        "driver_version": "580.95.05",
        "runtime_version": "13.0",
    },
    "h100-80gb": {
        "name": "NVIDIA H100 80GB HBM3",
        "vendor": "NVIDIA",
        "type": "cuda",
        "memory_gib": 80,
        "compute_capability": "9.0",
        "arch_family": "Hopper",
        "power": 700,
        "core_count": 16896,
        "driver_version": "550.127.05",
        "runtime_version": "12.4",
    },
    "a800-80gb": {
        "name": "NVIDIA A800-SXM4-80GB",
        "vendor": "NVIDIA",
        "type": "cuda",
        "memory_gib": 80,
        "compute_capability": "8.0",
        "arch_family": "Ampere",
        "power": 400,
        "core_count": 6912,
        "driver_version": "550.127.05",
        "runtime_version": "12.4",
    },
    "rtx4090-24gb": {
        "name": "NVIDIA GeForce RTX 4090",
        "vendor": "NVIDIA",
        "type": "cuda",
        "memory_gib": 24,
        "compute_capability": "8.9",
        "arch_family": "Ada",
        "power": 450,
        "core_count": 16384,
        "driver_version": "550.127.05",
        "runtime_version": "12.4",
    },
    "h20-141gb": {
        "name": "NVIDIA H20",
        "vendor": "NVIDIA",
        "type": "cuda",
        "memory_gib": 141,
        "compute_capability": "9.0",
        "arch_family": "Hopper",
        "power": 400,
        "core_count": 9984,
        "driver_version": "550.127.05",
        "runtime_version": "12.4",
    },
    "h20-96gb": {
        "name": "NVIDIA H20",
        "vendor": "NVIDIA",
        "type": "cuda",
        "memory_gib": 96,
        "compute_capability": "9.0",
        "arch_family": "Hopper",
        "power": 400,
        "core_count": 9984,
        "driver_version": "550.127.05",
        "runtime_version": "12.4",
    },
    "b200-180gb": {
        "name": "NVIDIA B200",
        "vendor": "NVIDIA",
        "type": "cuda",
        "memory_gib": 180,
        "compute_capability": "10.0",
        "arch_family": "Blackwell",
        "power": 1000,
        "core_count": 0,
        "driver_version": "580.95.05",
        "runtime_version": "13.0",
    },
    "rtx-pro-6000-96gb": {
        "name": "NVIDIA RTX PRO 6000 Blackwell Server Edition",
        "vendor": "NVIDIA",
        "type": "cuda",
        "memory_gib": 96,
        "compute_capability": "12.0",
        "arch_family": "Blackwell",
        "power": 600,
        "core_count": 24064,
        "driver_version": "580.95.05",
        "runtime_version": "13.0",
    },
    "rtx5090-32gb": {
        "name": "NVIDIA GeForce RTX 5090",
        "vendor": "NVIDIA",
        "type": "cuda",
        "memory_gib": 32,
        "compute_capability": "12.0",
        "arch_family": "Blackwell",
        "power": 575,
        "core_count": 21760,
        "driver_version": "580.95.05",
        "runtime_version": "13.0",
    },
    "l40s-48gb": {
        "name": "NVIDIA L40S",
        "vendor": "NVIDIA",
        "type": "cuda",
        "memory_gib": 48,
        "compute_capability": "8.9",
        "arch_family": "Ada",
        "power": 350,
        "core_count": 18176,
        "driver_version": "550.127.05",
        "runtime_version": "12.4",
    },
    "a100-40gb": {
        "name": "NVIDIA A100-SXM4-40GB",
        "vendor": "NVIDIA",
        "type": "cuda",
        "memory_gib": 40,
        "compute_capability": "8.0",
        "arch_family": "Ampere",
        "power": 400,
        "core_count": 6912,
        "driver_version": "550.127.05",
        "runtime_version": "12.4",
    },
    "t4-16gb": {
        "name": "Tesla T4",
        "vendor": "NVIDIA",
        "type": "cuda",
        "memory_gib": 16,
        "compute_capability": "7.5",
        "arch_family": "Turing",
        "power": 70,
        "core_count": 2560,
        "driver_version": "550.127.05",
        "runtime_version": "12.4",
    },
    "v100-32gb": {
        "name": "Tesla V100-SXM2-32GB",
        "vendor": "NVIDIA",
        "type": "cuda",
        "memory_gib": 32,
        "compute_capability": "7.0",
        "arch_family": "Volta",
        "power": 300,
        "core_count": 5120,
        "driver_version": "550.127.05",
        "runtime_version": "12.4",
    },
    "ascend-a3-64gb": {
        "name": "Ascend 910C",
        "vendor": "ascend",
        "type": "cann",
        "memory_gib": 64,
        # Atlas A3 / 910C: each card carries two dies, reported as two devices sharing a
        # device_index. The SoC name selects the CANN "a3" variant in GPUStack.
        "arch_family": "Ascend910_9372",
        "dies_per_card": 2,
        "power": 800,
        "core_count": 0,
        "driver_version": "25.0.0",
        "runtime_version": "8.2",
    },
}


@dataclass
class ServerConfig:
    url: str = "http://127.0.0.1:80"
    registration_token_env: str = "GPUSTACK_REGISTRATION_TOKEN"
    api_key_env: str = "GPUSTACK_API_KEY"
    cluster_id: int | None = None
    verify_ssl: bool = True
    request_timeout: float = 60
    # Deprecated and ignored: like the native Worker, a version mismatch only logs a warning.
    allow_version_mismatch: bool = False


@dataclass
class NetworkConfig:
    bind_host: str = "0.0.0.0"
    advertise_address: str = "127.0.0.1"
    worker_ip: str = "127.0.0.1"
    worker_ip_cidr: str | None = None
    api_port_base: int = 20100
    metrics_port_base: int = 21100
    instance_port_start: int = 40000
    instance_port_end: int = 40019
    instance_port_stride: int | None = None
    control_port: int = 20099
    # Dummy interface that carries the worker_ip_cidr aliases (created only when missing).
    worker_ip_interface: str = "workersim0"
    # Synthetic per-NPU RoCE addresses (native Ascend detection reports roce_ip). null disables.
    npu_roce_cidr: str | None = "10.200.0.0/16"

    def ip_for_slot(self, slot: int) -> str:
        if self.worker_ip_cidr is None:
            return self.worker_ip
        return str(ip_network(self.worker_ip_cidr).network_address + slot + 1)

    def roce_ip(self, slot: int, index: int) -> str | None:
        """Stable synthetic RoCE address: 64 device slots per Worker slot."""
        if self.npu_roce_cidr is None:
            return None
        return str(ip_network(self.npu_roce_cidr).network_address + slot * 64 + index + 1)

    def instance_ports_for_slot(self, slot: int) -> tuple[int, int]:
        stride = self.instance_port_stride
        if stride is None:
            stride = self.instance_port_end - self.instance_port_start + 1
        offset = 0 if self.worker_ip_cidr else slot * stride
        return self.instance_port_start + offset, self.instance_port_end + offset


@dataclass
class SimulationConfig:
    namespace: str = "workersim"
    data_dir: str = ".workersim"
    seed: int = 42
    heartbeat_interval: float = 30
    status_interval: float = 30
    reconcile_interval: float = 0
    model_state_interval: float = 3
    registration_rate: float = 5
    registration_concurrency: int = 8
    download_seconds: float = 1
    startup_seconds: float = 2
    model_requests_per_second: float = 2


@dataclass
class WorkerGroup:
    name_prefix: str = "sim-h100"
    count: int = 2
    gpu_profile: str = "h100-80gb"
    gpu_count: int = 8
    cpu_cores: int = 128
    memory_gib: int = 1024
    disk_gib: int = 4096
    reserved_ram_gib: int = 2
    reserved_vram_gib: int = 1
    labels: dict = field(default_factory=dict)
    gpu_name: str | None = None
    gpu_memory_gib: int | float | None = None
    # Optional device attributes for GPUs without a built-in template. Vendor and
    # runtime type always come from gpu_profile.
    gpu_compute_capability: str | None = None
    gpu_arch_family: str | None = None
    gpu_driver_version: str | None = None
    gpu_runtime_version: str | None = None
    # Workers per multi-node NVLink domain (e.g. 18 for NVL72 with 4 GPUs/worker). Each domain
    # reports a distinct nvidia.com/gpu.clique topology hint, like the native NVML fabric probe.
    nvlink_domain_workers: int | None = None
    # Reported verbatim as WorkerStatus.kv_transfer_ifname (native --kv-transfer-ifname).
    kv_transfer_ifname: str | None = None

    def resolved_gpu_profile(self) -> dict:
        """Resolve per-group overrides without changing the shared template."""
        profile = dict(PROFILES[self.gpu_profile])
        if self.gpu_name is not None:
            profile["name"] = self.gpu_name.strip()
        if self.gpu_memory_gib is not None:
            profile["memory_gib"] = self.gpu_memory_gib
        for key in GPU_ATTRIBUTE_OVERRIDES:
            value = getattr(self, "gpu_" + key)
            if value is not None:
                profile[key] = value.strip()
        return profile


@dataclass(frozen=True)
class WorkerSpec:
    name: str
    slot: int
    group: WorkerGroup
    group_index: int = 0


@dataclass
class Config:
    server: ServerConfig = field(default_factory=ServerConfig)
    network: NetworkConfig = field(default_factory=NetworkConfig)
    simulation: SimulationConfig = field(default_factory=SimulationConfig)
    worker_groups: list[WorkerGroup] = field(default_factory=lambda: [WorkerGroup()])

    def workers(self) -> list[WorkerSpec]:
        result = []
        for group in self.worker_groups:
            for number in range(1, group.count + 1):
                result.append(
                    WorkerSpec(
                        f"{group.name_prefix}-{number:03d}", len(result), group, number - 1
                    )
                )
        return result

    def validate(self) -> None:
        import math
        import re

        url = urlparse(self.server.url)
        if url.scheme not in ("http", "https") or not url.hostname or url.query or url.fragment:
            raise ValueError("server.url must be an HTTP(S) server root URL")
        if url.username or url.password or url.path.rstrip("/").endswith("/v2"):
            raise ValueError("Use a server root URL without credentials or the /v2 suffix")
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", self.simulation.namespace):
            raise ValueError("simulation.namespace must contain only letters, digits, _ or -")
        for name in (
            "heartbeat_interval",
            "status_interval",
            "registration_rate",
            "model_state_interval",
        ):
            if getattr(self.simulation, name) <= 0:
                raise ValueError(f"simulation.{name} must be positive")
        if min(self.simulation.download_seconds, self.simulation.startup_seconds) < 0:
            raise ValueError("Simulation delays cannot be negative")
        rate = self.simulation.model_requests_per_second
        if type(rate) not in (int, float) or not math.isfinite(rate) or rate < 0:
            raise ValueError("simulation.model_requests_per_second must be finite and nonnegative")
        if self.server.request_timeout <= 0:
            raise ValueError("server.request_timeout must be positive")
        if self.simulation.reconcile_interval < 0:
            raise ValueError("simulation.reconcile_interval must be nonnegative")
        concurrency = self.simulation.registration_concurrency
        if type(concurrency) is not int or not 1 <= concurrency <= MAX_WORKERS:
            raise ValueError(f"simulation.registration_concurrency must be 1..{MAX_WORKERS}")
        for name in ("advertise_address", "worker_ip"):
            value = getattr(self.network, name)
            if not value or any(c in value for c in "/: \t\n") or value == "0.0.0.0":
                raise ValueError(f"network.{name} must be a reachable IPv4 address or hostname")
        for group in self.worker_groups:
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", group.name_prefix):
                raise ValueError("Worker name prefixes must contain only letters, digits, _ or -")
            if group.gpu_profile not in PROFILES:
                raise ValueError(
                    f"Unknown GPU profile: {group.gpu_profile}. "
                    f"Available: {', '.join(sorted(PROFILES))}"
                )
            if group.gpu_name is not None and (
                not isinstance(group.gpu_name, str) or not group.gpu_name.strip()
            ):
                raise ValueError("gpu_name must be a nonempty string or null")
            for key in GPU_ATTRIBUTE_OVERRIDES:
                value = getattr(group, "gpu_" + key)
                if value is not None and (not isinstance(value, str) or not value.strip()):
                    raise ValueError(
                        f"gpu_{key} must be a nonempty, quoted string (e.g. \"8.6\") or null"
                    )
            if group.gpu_compute_capability is not None:
                if "compute_capability" not in PROFILES[group.gpu_profile]:
                    raise ValueError("gpu_compute_capability requires an NVIDIA GPU profile")
                if not re.fullmatch(r"\d{1,2}\.\d{1,2}", group.gpu_compute_capability.strip()):
                    raise ValueError("gpu_compute_capability must look like \"8.6\"")
            if group.gpu_memory_gib is not None:
                memory = group.gpu_memory_gib
                try:
                    memory_bytes = int(memory * GIB) if type(memory) in (int, float) else 0
                except (ValueError, OverflowError):
                    memory_bytes = 0
                if memory_bytes <= 0:
                    raise ValueError("gpu_memory_gib must be a positive finite number of GiB")
            gpu = group.resolved_gpu_profile()
            integer_fields = (
                "count",
                "gpu_count",
                "cpu_cores",
                "memory_gib",
                "disk_gib",
                "reserved_ram_gib",
                "reserved_vram_gib",
            )
            if any(type(getattr(group, k)) is not int for k in integer_fields):
                raise ValueError("Worker counts and capacities must be integers")
            if group.count < 0 or not 1 <= group.gpu_count <= 64:
                raise ValueError("Worker count must be nonnegative; GPU count must be 1..64")
            if min(group.cpu_cores, group.memory_gib, group.disk_gib) <= 0:
                raise ValueError("Worker CPU, memory and disk capacities must be positive")
            if not 0 <= group.reserved_ram_gib < group.memory_gib:
                raise ValueError("Reserved RAM must be smaller than worker memory")
            if not 0 <= group.reserved_vram_gib * GIB < int(gpu["memory_gib"] * GIB):
                raise ValueError("Reserved VRAM must be smaller than GPU memory")
            dies = gpu.get("dies_per_card", 1)
            if group.gpu_count % dies:
                raise ValueError(
                    f"{group.gpu_profile} has {dies} dies per card; "
                    f"gpu_count must be a multiple of {dies}"
                )
            domain = group.nvlink_domain_workers
            if domain is not None and (type(domain) is not int or domain < 1):
                raise ValueError("nvlink_domain_workers must be a positive integer or null")
            if domain is not None and gpu.get("vendor") != "NVIDIA":
                raise ValueError("nvlink_domain_workers requires an NVIDIA GPU profile")
            if group.kv_transfer_ifname is not None and not isinstance(
                group.kv_transfer_ifname, str
            ):
                raise ValueError("kv_transfer_ifname must be a string or null")
            if not isinstance(group.labels, dict) or any(
                not isinstance(k, str) or not isinstance(v, str) for k, v in group.labels.items()
            ):
                raise ValueError("Worker labels must be string pairs")
        workers = self.workers()
        if not 1 <= len(workers) <= MAX_WORKERS:
            raise ValueError(f"This release supports 1..{MAX_WORKERS} configured Workers")
        if len({w.name for w in workers}) != len(workers):
            raise ValueError("Worker names must be unique across groups")
        count = len(workers)
        n = self.network
        if not isinstance(n.worker_ip_interface, str) or not re.fullmatch(
            r"workersim[a-z0-9]{0,6}", n.worker_ip_interface
        ):
            raise ValueError("network.worker_ip_interface must be workersim plus 0-6 [a-z0-9]")
        if n.worker_ip_cidr is not None:
            network = ip_network(n.worker_ip_cidr)
            if not isinstance(network, IPv4Network) or not any(
                network.subnet_of(ip_network(private))
                for private in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8")
            ):
                raise ValueError("network.worker_ip_cidr must be a private or loopback IPv4 subnet")
            if network.num_addresses - 2 < count:
                raise ValueError("network.worker_ip_cidr has insufficient usable node addresses")
        if n.npu_roce_cidr is not None:
            roce = ip_network(n.npu_roce_cidr)
            if not isinstance(roce, IPv4Network):
                raise ValueError("network.npu_roce_cidr must be an IPv4 subnet or null")
            if roce.num_addresses - 2 < count * 64:
                raise ValueError("network.npu_roce_cidr has insufficient addresses for all NPUs")
        ports = [
            n.control_port,
            *range(n.api_port_base, n.api_port_base + count),
            *range(n.metrics_port_base, n.metrics_port_base + count),
        ]
        if any(type(p) is not int or not 1024 <= p <= 65535 for p in ports):
            raise ValueError("Worker, metrics and control ports must be in 1024..65535")
        if len(set(ports)) != len(ports):
            raise ValueError("Worker, metrics and control port ranges overlap")
        if not 1024 <= n.instance_port_start <= n.instance_port_end <= 65535:
            raise ValueError("Invalid instance port range")
        if n.instance_port_stride is not None and (
            type(n.instance_port_stride) is not int or not 0 <= n.instance_port_stride <= 65535
        ):
            raise ValueError("instance_port_stride must be a nonnegative integer")
        width = n.instance_port_end - n.instance_port_start + 1
        if (
            not n.worker_ip_cidr
            and count > 1
            and n.instance_port_stride is not None
            and 0 < n.instance_port_stride < width
        ):
            raise ValueError(
                "Per-Worker instance port blocks overlap; use stride 0 for a shared pool"
            )
        for worker in workers:
            low, high = n.instance_ports_for_slot(worker.slot)
            if high > 65535:
                raise ValueError("Per-Worker instance port blocks exceed port 65535")
            if any(low <= port <= high for port in ports):
                raise ValueError("Instance port range overlaps another listener")


def _section(cls, value):
    if not isinstance(value, dict):
        raise ValueError(f"{cls.__name__} must be a mapping")
    unknown = set(value) - {f.name for f in fields(cls)}
    if unknown:
        raise ValueError(f"Unknown {cls.__name__} fields: {', '.join(sorted(unknown))}")
    return cls(**value)


def load_config(path: str | Path) -> Config:
    path = Path(path).resolve()
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict) or set(raw) - {"server", "network", "simulation", "worker_groups"}:
        raise ValueError("Invalid top-level configuration fields")
    config = Config(
        server=_section(ServerConfig, raw.get("server", {})),
        network=_section(NetworkConfig, raw.get("network", {})),
        simulation=_section(SimulationConfig, raw.get("simulation", {})),
        worker_groups=[_section(WorkerGroup, g) for g in raw.get("worker_groups", [{}])],
    )
    data_dir = Path(config.simulation.data_dir)
    if not data_dir.is_absolute():
        config.simulation.data_dir = str(path.parent / data_dir)
    config.validate()
    return config
