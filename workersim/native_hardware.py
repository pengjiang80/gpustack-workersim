"""Supply virtual hardware to GPUStack 2.3.1's native WorkerStatusCollector."""

from types import SimpleNamespace

from workersim.hardware import Hardware


class _ProfileDetector:
    """GPU and system detector for one virtual machine in its own Worker process."""

    def __init__(self, context):
        self.context = context
        self.hardware = Hardware(context.config, context.spec)

    def is_available(self) -> bool:
        return True

    def sample(self) -> dict:
        worker = self.context.worker
        worker_id = worker.worker_id() if worker is not None else None
        instances, running = {}, set()
        # The status and metrics threads can sample while an engine starts or stops.
        # Only inspected local records contribute usage. Allocation stays server-owned.
        if worker_id is not None:
            for record in list(self.context.engines.values()):
                instance = record.instance
                key = instance["id"]
                instances[key] = instance
                if record.phase == "running":
                    running.add(key)
        return self.hardware.sample(worker_id, instances, running)

    def gather_system_info(self):
        from gpustack.schemas.workers import SystemInfo

        sample = self.sample()
        return SystemInfo.model_validate({k: sample[k] for k in SystemInfo.model_fields})

    def gather_gpu_info(self):
        from gpustack.schemas.workers import GPUDeviceStatus

        return [GPUDeviceStatus.model_validate(gpu) for gpu in self.sample()["gpu_devices"]]


def install(context) -> None:
    """Install before constructing the native Worker, once in each child process.

    The native collector controls initial registration, topology, reservations and
    status reports. The Server assigns the UUID and WorkerManager persists it in
    the individual Worker's data directory.
    """
    from gpustack.detectors.detector_factory import DetectorFactory
    from gpustack.worker import collector

    detector = _ProfileDetector(context)

    def factory(**kwargs):
        # Providing both detectors prevents fallback to fastfetch or runtime probes.
        return DetectorFactory(
            device="workersim",
            gpu_detectors={"workersim": [detector]},
            system_info_detector=detector,
        )

    collector.DetectorFactory = factory
    # Limit the hostname override to the collector, leaving network clients alone.
    collector.socket = SimpleNamespace(gethostname=lambda: context.spec.name)
