"""CPU-only inference runtime for GPUStack v2.3.1's native ServeManager.

Only the child launcher and local container operations are virtual. The manager
allocates the ports, watches assignments, reports state, probes HTTP and reaps
the workload. Each Worker owns at most one extra thread for its HTTP listeners.
"""

import asyncio
import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from ipaddress import IPv4Address
from itertools import count
from types import SimpleNamespace

import aiohttp
from aiohttp import web

from workersim.http_server import engine_response, listen
from workersim.model_metrics import SyntheticTraffic
from workersim.runtime import Record


def _identity(item):
    fields = ("id", "model_id", "group_id", "role", "restart_count", "worker_id")
    return {k: item.get(k) for k in fields}


def _fleet_port(config, slot, port):
    """Honor published ports retained across a move, within this fleet's pool only.

    GPUStack's _assign_local_ports reuses mi.port before looking at the new
    Worker's allocation range. Separate blocks on one IP avoid initial clashes,
    but a relocated instance can legitimately retain its old port. Never widen
    the allowed set to cover stride gaps, control ports or a different IP.
    """
    if type(port) is not int:
        return False
    network = config.network
    low, high = network.instance_ports_for_slot(slot)
    if low <= port <= high:
        return True
    if network.worker_ip_cidr:
        return False
    for spec in config.workers():
        low, high = network.instance_ports_for_slot(spec.slot)
        if low <= port <= high:
            return True
    return False


def _local_ip(ip):
    """A private subnet alone is not evidence that the target is on this host."""
    try:
        address = IPv4Address(ip)
        if str(address) != ip or address.is_unspecified or address.is_multicast:
            return False
        if address.is_loopback:
            return True
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind((ip, 0))
        return True
    except (ValueError, OSError):
        return False


async def _verify(client, url, item):
    # url is constructed only from our fleet layout and a watched allocation.
    # Never send the request body, caller headers or credentials to a peer.
    try:
        async with client.get(url + "/_workersim/peer", allow_redirects=False) as response:
            return response.status == 200 and await response.json() == _identity(item)
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return False


async def _router_view(context, record, request):
    """Adapt live native peers to the same membership API as in-process WorkerSim."""
    instance = record.instance
    network = context.config.network
    cache = context.worker.clientset().model_instances
    snapshot = cache._list_from_cache({"model_id": instance["model_id"]})
    if snapshot is None:
        raise web.HTTPServiceUnavailable(text="Worker watch is reconnecting")
    slots = {spec.name: spec.slot for spec in context.config.workers()}
    candidates = {}
    for member in snapshot.items:
        if (
            member.model_id != instance["model_id"]
            or not instance.get("group_id")
            or member.group_id != instance["group_id"]
            or member.role not in ("prefill", "decode")
            or member.state != "running"
            or member.draining_since
            or getattr(member, "deleted_at", None)
            or member.worker_name not in slots
        ):
            continue
        slot = slots[member.worker_name]
        ip = network.ip_for_slot(slot)
        if ip != member.worker_ip or not _fleet_port(context.config, slot, member.port):
            continue
        if _local_ip(ip):
            candidates[f"http://{ip}:{member.port}"] = member.model_dump(mode="json")

    path = request.path.removeprefix("/proxy")
    if request.method == "POST" and path in ("/workers", "/v1/chat/completions"):
        if path == "/workers":
            body = await request.json()
            if not isinstance(body, dict) or not isinstance(body.get("url"), str):
                raise web.HTTPBadRequest(text="Expected a worker URL")
            urls = [url for url in candidates if url == body["url"]]
        else:
            urls = [url for url in candidates if url in record.router_registry]
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=1)) as client:
            alive = await asyncio.gather(*(_verify(client, u, candidates[u]) for u in urls))
        candidates = {u: candidates[u] for u, ok in zip(urls, alive, strict=True) if ok}

    # Build a request-local view. The registry itself persists for this router
    # generation and is populated by the Server's real POST /workers requests.
    workers = []
    for item in candidates.values():
        peer = Record(item, item.get("restart_count") or 0, phase="running", port=item["port"])
        workers.append(
            SimpleNamespace(
                online=True,
                worker_id=item["worker_id"],
                ip=item["worker_ip"],
                runtime=SimpleNamespace(records={item["id"]: peer}),
            )
        )
    worker = SimpleNamespace(
        worker_id=instance["worker_id"], fleet=SimpleNamespace(workers=workers)
    )
    return Record(
        instance,
        record.generation,
        worker=worker,
        model=record.model,
        traffic=record.traffic,
        router_registry=record.router_registry,
    )


def _app(context, record):
    async def handle(request):
        if record.phase != "running":
            raise web.HTTPServiceUnavailable()
        item = record.instance
        if request.path == "/_workersim/peer":
            return web.json_response(_identity(item))
        view = record
        if item.get("role") == "router" and request.path.removeprefix("/proxy").startswith(
            ("/workers", "/v1/chat/completions", "/metrics")
        ):
            view = await _router_view(context, record, request)
        return await engine_response(request, item, record.traffic, record=view)

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handle)
    return app


@dataclass
class _Engine(Record):
    # The orphan grace period starts at local launch, not row creation.
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class _Runtime:
    def __init__(self, context, sm):
        self.context = context
        self.sm = sm
        self.engines = context.engines
        self.lock = threading.Lock()
        self.loop = None
        self.thread = None

    def _run(self, coro):
        if self.loop is None:
            self.loop = asyncio.new_event_loop()
            self.thread = threading.Thread(
                target=self.loop.run_forever, name="workersim-engines", daemon=True
            )
            self.thread.start()
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result()

    async def _open(self, record):
        metrics = (record.instance.get("named_ports") or {}).get("prometheus") or {}
        try:
            for port in {record.port, metrics.get("base", record.port)}:
                if not _fleet_port(self.context.config, self.context.spec.slot, port):
                    raise ValueError("Native engine port outside fleet allocation")
                record.listeners[port] = await listen(
                    _app(self.context, record), self.context.ip, port
                )
        except BaseException:
            await self._cleanup(record)
            raise

    async def _cleanup(self, record):
        record.phase = "stopped"
        for runner in record.listeners.values():
            await runner.cleanup()
        record.listeners.clear()

    def start(self, mi, backend, worker_id):
        if mi.worker_id != worker_id or mi.spans_workers:
            raise ValueError("Native simulation currently supports single-host replicas only")
        if mi.worker_ip != self.context.ip:
            raise ValueError("Engine IP does not match Worker")
        item = mi.model_dump(mode="json")
        record = _Engine(item, mi.restart_count or 0, phase="initializing", port=mi.port)
        record.model = {"backend": item.get("backend") or backend}
        with self.lock:
            if mi.name in self.engines:
                raise RuntimeError("Engine already running")
            self._run(self._open(record))
            self.engines[mi.name] = record

    def status(self, name):
        record = self.engines.get(name)
        if record is None:
            return None
        item = record.instance
        # The real child waits for STARTING. Observe the same transition on
        # the manager's existing watch without opening another subscription.
        if record.phase == "initializing":
            current = self.context.worker.clientset().model_instances.get_cached(item["id"])
            if (
                current is not None
                and (current.restart_count or 0) == record.generation
                and current.worker_id == item["worker_id"]
                and current.port == record.port
                and current.state in ("starting", "running")
                and not current.draining_since
            ):
                record.phase = "starting"
                record.due = time.monotonic() + self.context.config.simulation.startup_seconds
        if record.phase == "starting" and time.monotonic() >= record.due:
            config = self.context.config.simulation
            record.traffic = SyntheticTraffic(
                item["id"] + record.generation + config.seed, config.model_requests_per_second
            )
            record.phase = "running"
        states = self.sm.WorkloadStatusStateEnum
        return self.sm.WorkloadStatus(
            name=name,
            created_at=record.created_at,
            labels={"gpustack.ai/model-instance-id": str(item["id"])},
            state=states.RUNNING if record.phase == "running" else states.INITIALIZING,
        )

    def list(self):
        return [s for name in list(self.engines) if (s := self.status(name)) is not None]

    def delete(self, name):
        with self.lock:
            if record := self.engines.get(name):
                self._run(self._cleanup(record))
                del self.engines[name]

    def close(self):
        for name in list(self.engines):
            self.delete(name)
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join()
            self.loop.close()
            self.loop = None


def install(context):
    """Install in one isolated native Worker process before creating its manager."""
    from gpustack.worker import benchmark_manager, cache_service_manager, workload_cleaner
    from gpustack.worker import serve_manager as sm

    runtime = _Runtime(context, sm)
    # No OS process owns these synthetic launch IDs. Never signal a host PID.
    pids = count(1 << 30)

    class Provisioner:
        def __init__(self, *, target, args):
            if target is not sm.ServeManager._serve_model_instance or len(args) != 8:
                raise ValueError("Unsupported native launcher or managed multi-rank workload")
            self.instance, self.backend, self.worker_id = args[0], args[1], args[5]
            self.pid = next(pids)

        def start(self):
            runtime.start(self.instance, self.backend, self.worker_id)

        def is_alive(self):
            return False

        def join(self, timeout=None):
            pass

    def unsupported(*args, **kwargs):
        raise ValueError("Native simulation cannot launch managed containers")

    # Keep the native watches and failure reports, but never reach a real
    # deployment backend, including through non-model workload types.
    benchmark_manager.multiprocessing = SimpleNamespace(Process=unsupported)
    cache_service_manager.run_provisioning = unsupported
    for manager in (benchmark_manager, cache_service_manager):
        manager.get_workload = lambda *args, **kwargs: None
        manager.delete_workload = lambda *args, **kwargs: None

    # Both modules import their own runtime functions. Leave the cleaner's
    # authoritative Server list, grace period and orphan decisions untouched.
    sm.multiprocessing = SimpleNamespace(Process=Provisioner, Pipe=sm.multiprocessing.Pipe)
    sm.get_workload = runtime.status
    sm.list_workloads = workload_cleaner.list_workloads = runtime.list
    sm.delete_workload = workload_cleaner.delete_workload = runtime.delete
    sm.create_workload = unsupported
    sm.ServeManager._legacy_preparers_absent = lambda self, mi: True
    sm.ServeManager._start_container_log_persistence = lambda *args, **kwargs: None
    sm.ServeManager._ensure_container_log_persistence = lambda *args, **kwargs: None
    return runtime
