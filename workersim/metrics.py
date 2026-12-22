"""GPUStack Worker exporter for node, hardware and runtime observations."""

from collections import Counter
from math import isfinite

from workersim.model_metrics import Family, render_families

# (name, help) in native exporter order; all are gauges keyed by worker (+ gpu / mountpoint).
_NODE = (
    ("uptime_seconds", "Uptime in seconds of the worker node"),
    ("cpu_cores", "Total CPUs cores of the worker node"),
    ("cpu_utilization_rate", "Rate of CPU utilization on the worker node"),
    ("memory_total_bytes", "Total memory in bytes of the worker node"),
    ("memory_used_bytes", "Memory used in bytes of the worker node"),
    ("memory_utilization_rate", "Rate of memory utilization on the worker node"),
)
_GPU = (
    ("gpu_cores", "Total GPUs cores of the worker node"),
    ("gpu_utilization_rate", "Rate of GPU utilization on the worker node"),
    ("gpu_temperature_celsius", "GPU temperature in celsius of the worker node"),
    ("gpu_power_limit_watts", "GPU power management limit in watts of the worker node"),
    ("gpu_power_used_watts", "GPU power usage in watts of the worker node"),
    ("gram_total_bytes", "Total GPU RAM in bytes of the worker node"),
    ("gram_allocated_bytes", "Allocated GPU RAM in bytes of the worker node"),
    ("gram_used_bytes", "GPU RAM used in bytes of the worker node"),
    ("gram_utilization_rate", "Rate of GPU RAM utilization on the worker node"),
)
_FS = (
    ("filesystem_total_bytes", "Total filesystem in bytes of the worker node"),
    ("filesystem_used_bytes", "Total filesystem used in bytes of the worker node"),
    ("filesystem_utilization_rate", "Rate of filesystem utilization on the worker node"),
)


def _rate(used, total):
    return round(used / total, 6) * 100 if used is not None and total else None


def _gpu_identity(device):
    uuid = device.get("uuid")
    if not isinstance(uuid, str) or uuid.strip().lower() in ("", "unknown", "n/a", "none"):
        return None
    index, chip = device.get("index"), device.get("device_chip_index")
    if any(type(value) is not int or value < 0 for value in (index, chip)):
        return None
    return uuid.strip(), str(chip)


def _verified_devices(devices):
    """Only unambiguous inventory indexes and UUID/chip pairs can carry history."""
    indexes = Counter(device.get("index") for device in devices)
    identities = [_gpu_identity(device) for device in devices]
    counts = Counter(identities)
    for device, identity in zip(devices, identities, strict=True):
        if identity and indexes[device["index"]] == 1 and counts[identity] == 1:
            yield device, identity


def _hardware_families(status: dict, identity: dict) -> list[Family]:
    """Use the same status sample and verified Worker owner for every resource."""
    families = {}
    descriptions = {"host": "whole worker", "filesystem": "filesystem", "gpu": "device"}

    def gauge(group, key, labels, value):
        if type(value) not in (int, float) or not isfinite(value):
            return
        if key.endswith("_percent") and not 0 <= value <= 100:
            return
        if key.endswith(("_bytes", "_watts")) and value < 0:
            return
        name = f"gpustack:worker_{group}_{key}"
        if name not in families:
            doc = f"Owner-qualified {descriptions[group]} {key}"
            families[name] = Family(name, "gauge", doc)
        families[name].samples.append((name, labels, value))

    cpu, memory = status.get("cpu") or {}, status.get("memory") or {}
    gauge("host", "cpu_utilization_percent", identity, cpu.get("utilization_rate"))
    gauge("host", "memory_used_bytes", identity, memory.get("used"))
    gauge("host", "memory_total_bytes", identity, memory.get("total"))

    disks = status.get("filesystem") or []
    mounts = Counter(disk.get("mount_point") for disk in disks)
    for disk in disks:
        mount = disk.get("mount_point")
        if not mount or mounts[mount] != 1:
            continue
        labels = identity | {"mountpoint": mount}
        used, total = disk.get("used"), disk.get("total")
        gauge("filesystem", "used_bytes", labels, used)
        gauge("filesystem", "total_bytes", labels, total)
        if used is not None and total and total > 0:
            gauge("filesystem", "utilization_percent", labels, 100 * used / total)

    info = Family(
        "gpustack:worker_gpu_identity",
        "info",
        "Owner-qualified UUID/chip to reported device index mapping",
    )
    families[info.name] = info
    for device, (uuid, chip) in _verified_devices(status.get("gpu_devices") or []):
        labels = identity | {"gpu_uuid": uuid, "gpu_chip_index": chip}
        mapping = labels | {"gpu_index": str(device["index"])}
        info.samples.append((info.name + "_info", mapping, 1.0))
        memory = device.get("memory") or {}
        gauge("gpu", "memory_used_bytes", labels, memory.get("used"))
        gauge("gpu", "memory_total_bytes", labels, memory.get("total"))
        # A MIG slice has its own memory, but shares the parent card's sensors.
        if not uuid.upper().startswith("MIG-"):
            core = device.get("core") or {}
            gauge("gpu", "utilization_percent", labels, core.get("utilization_rate"))
            gauge("gpu", "power_watts", labels, device.get("power_used"))
            gauge("gpu", "temperature_celsius", labels, device.get("temperature"))
    return [family for family in families.values() if family.samples]


def node_families(worker) -> list[Family]:
    status = worker.status_payload()["status"]
    dev = worker.target.is_dev
    _, allocated_vram = worker.hardware.allocated(worker.worker_id, worker.instances)
    base = {"worker_id": str(worker.worker_id), "worker_name": worker.spec.name,
            "instance": worker.ip}

    def family(name, doc, kind="gauge"):
        return Family("gpustack:worker_node_" + name, kind, doc)

    os_info = Family("gpustack:worker_node_os", "info", "Operating system information")
    os_info.samples.append((os_info.name + "_info", base | {
        "name": status["os"]["name"], "version": status["os"]["version"]}, 1.0))
    kernel = Family("gpustack:worker_node_kernel", "info", "Kernel information")
    kernel.samples.append((kernel.name + "_info", base | status["kernel"], 1.0))
    node = {key: family(key, doc) for key, doc in _NODE}
    node["uptime_seconds"].samples.append((node["uptime_seconds"].name, base,
                                           float(status["uptime"]["uptime"])))
    cpu, memory = status.get("cpu") or {}, status.get("memory") or {}
    for key, value in (
        ("cpu_cores", cpu.get("total")),
        ("cpu_utilization_rate", cpu.get("utilization_rate")),
        ("memory_total_bytes", memory.get("total")),
        ("memory_used_bytes", memory.get("used")),
        ("memory_utilization_rate", _rate(memory.get("used"), memory.get("total"))),
    ):
        if value is not None and isfinite(value):
            node[key].samples.append((node[key].name, base, float(value)))
    gpu_name = "gpustack:worker_node_gpu" if dev else "worker_node_gpu"
    gpu_info = Family(gpu_name, "info", "GPU information")
    gpu = {key: family(key, doc) for key, doc in _GPU}
    unassigned = None if dev else 0
    for index, device in enumerate(status.get("gpu_devices") or []):
        labels = base | {"gpu_index": str(index), "gpu_name": device["name"],
                         "gpu_chip_index": "0"}
        gpu_info.samples.append((gpu_info.name + "_info", labels, 1.0))
        core, memory = device.get("core") or {}, device.get("memory") or {}
        for key, value in (
            ("gpu_cores", core.get("total")),
            ("gpu_utilization_rate", core.get("utilization_rate")),
            ("gpu_temperature_celsius", device.get("temperature")),
            ("gpu_power_limit_watts", device.get("power")),
            ("gpu_power_used_watts", device.get("power_used")),
            ("gram_total_bytes", memory.get("total")),
            ("gram_allocated_bytes", allocated_vram.get(device.get("index"), unassigned)),
            ("gram_used_bytes", memory.get("used")),
            ("gram_utilization_rate", _rate(memory.get("used"), memory.get("total"))),
        ):
            if value is not None and isfinite(value):
                gpu[key].samples.append((gpu[key].name, labels, float(value)))
    fs = {key: family(key, doc) for key, doc in _FS}
    for disk in status.get("filesystem") or []:
        labels = base | {"mountpoint": disk.get("mount_point")}
        for key, value in (
            ("filesystem_total_bytes", disk.get("total")),
            ("filesystem_used_bytes", disk.get("used")),
            ("filesystem_utilization_rate", _rate(disk.get("used"), disk.get("total"))),
        ):
            if value is not None and isfinite(value):
                fs[key].samples.append((fs[key].name, labels, float(value)))
    identity = worker.hardware_identity() if dev else None
    hardware = _hardware_families(status, identity) if identity else []
    return [*hardware, os_info, kernel, *node.values(), gpu_info, *gpu.values(), *fs.values()]


def simulator_families(worker) -> list[Family]:
    """WorkerSim-only health series, kept separate from every native family."""
    base = {"worker_id": str(worker.worker_id), "worker_name": worker.spec.name,
            "instance": worker.ip}
    allocated_ram, _ = worker.hardware.allocated(worker.worker_id, worker.instances)
    rows = [
        ("workersim_worker_simulated", "gauge", base, 1),
        ("workersim_worker_online", "gauge", base, int(worker.online)),
        ("workersim_worker_watch_connected", "gauge", base, int(worker.watch_connected)),
        ("workersim_worker_file_watch_connected", "gauge", base,
         int(worker.file_watch_connected)),
        ("workersim_worker_report_errors", "counter", base, worker.report_errors),
        ("workersim_worker_stale_reports", "counter", base, worker.stale_reports),
        ("workersim_worker_deleted_assignments", "counter", base, worker.deleted_assignments),
        ("workersim_worker_restarts_requested", "counter", base, worker.restarts_requested),
        ("workersim_worker_instances_running", "gauge", base, len(worker.runtime.running_ids)),
        ("workersim_worker_ram_allocated_bytes", "gauge", base, allocated_ram),
    ]
    families = {}
    for name, kind, labels, value in rows:
        family = families.setdefault(name, Family(name, kind, "WorkerSim simulator state"))
        family.samples.append((name + ("_total" if kind == "counter" else ""), labels, value))
    events = Family("workersim_worker_watch_events", "counter", "WorkerSim watch events")
    for resource, count in worker.event_counts.items():
        events.samples.append((events.name + "_total", base | {"resource": resource}, count))
    return [*families.values(), events]


def render(worker) -> str:
    return render_families(
        [*node_families(worker), *worker.runtime_metrics.unified.fresh(),
         *simulator_families(worker)]
    )


def render_raw(worker) -> str:
    return render_families(worker.runtime_metrics.raw.fresh())
