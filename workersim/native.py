"""Linux prefork supervisor for the GPUStack v2.3.1 Worker image.

Only the parent runs the read-only fleet status endpoint. Each child owns one
native Worker, including its API, clients, credentials, watch caches and threads.
"""

import asyncio
import gc
import hashlib
import json
import logging
import os
import select
import signal
import socket
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

from workersim import NATIVE_VERSION, TARGET_COMMIT, __version__
from workersim.native_contract import WATCH_RESOURCES
from workersim.quickstart import build_config, describe, parse, profiles_table

LOG = logging.getLogger("workersim.native")


def verify_release():
    import gpustack

    root = Path(gpustack.__file__).parent
    audit = json.loads((Path(__file__).parent / "data/native_worker_sources.json").read_text())
    if (
        gpustack.__version__ != NATIVE_VERSION
        or len(gpustack.__git_commit__) < 7
        or not TARGET_COMMIT.startswith(gpustack.__git_commit__)
        or audit["target_commit"] != TARGET_COMMIT
    ):
        raise RuntimeError("Expected the pinned GPUStack v2.3.1 release image")
    for name, digest in audit["sha256"].items():
        if hashlib.sha256((root / name).read_bytes()).hexdigest() != digest:
            raise RuntimeError(f"Unexpected GPUStack source file: {name}")


def worker_options(ctx):
    spec, net = ctx.spec, ctx.config.network
    low, high = net.instance_ports_for_slot(spec.slot)
    return dict(
        data_dir=str(ctx.data_dir),
        server_url=ctx.config.server.url,
        worker_name=spec.name,
        worker_ip=ctx.ip,
        worker_ifname="eth0",
        kv_transfer_ifname=spec.group.kv_transfer_ifname,
        advertise_address=ctx.ip if net.worker_ip_cidr else net.advertise_address,
        worker_port=net.api_port_base + spec.slot,
        worker_metrics_port=net.metrics_port_base + spec.slot,
        service_port_range=f"{low}-{high}",
        disable_openapi_docs=True,
        system_reserved={"ram": spec.group.reserved_ram_gib, "vram": spec.group.reserved_vram_gib},
        system_default_container_registry="docker.io",
    )


def bind_exporter(ip):
    # The native exporter hardcodes 0.0.0.0. Confine that listener to this
    # Worker's private address without altering uvicorn in any other module.
    from gpustack.worker import exporter

    original = exporter.uvicorn

    def config(*args, **kwargs):
        return original.Config(*args, **(kwargs | {"host": ip}))

    exporter.uvicorn = SimpleNamespace(Config=config, Server=original.Server)


def snapshot(ctx):
    worker = ctx.worker
    client = getattr(worker, "_clientset", None)
    watches = {
        key: bool(getattr(getattr(client, key.replace("-", "_"), None), "_watch_started", False))
        for key in WATCH_RESOURCES
    }
    return dict(
        pid=os.getpid(),
        name=ctx.spec.name,
        worker_id=worker.worker_id(),
        ip=ctx.ip,
        registered=worker.worker_id() is not None,
        watch_states=watches,
        watch_connected=watches["model-instances"],
        file_watch_connected=watches["model-files"],
        assignments=[
            dict(
                id=r.instance["id"],
                model_id=r.instance["model_id"],
                role=r.instance.get("role"),
                port=r.port,
                phase=r.phase,
                generation=r.generation,
            )
            for r in list(ctx.engines.values())
        ],
    )


async def monitor(ctx, channel):
    while True:
        try:
            channel.send(json.dumps(snapshot(ctx)).encode())
        except OSError:
            pass  # A slow status consumer must never block a heartbeat.
        await asyncio.sleep(2)


async def run_worker(ctx, channel):
    from gpustack.config.config import Config, set_global_config
    from gpustack.worker.worker import Worker

    from workersim import native_engine, native_files, native_hardware

    ctx.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    native_hardware.install(ctx)
    native_files.install(ctx)
    runtime = native_engine.install(ctx)
    bind_exporter(ctx.ip)
    token = os.environ.get(ctx.config.server.registration_token_env)
    if not token:
        raise RuntimeError("Missing cluster registration token")
    cfg = Config(token=token, **worker_options(ctx))
    set_global_config(cfg)
    ctx.worker = Worker(cfg)
    ctx.worker._address = ctx.ip
    reporter = asyncio.create_task(monitor(ctx, channel))
    try:
        # Skip only the CLI's tool/template downloads and Kubernetes bootstrap.
        # All control-plane tasks below are started by GPUStack itself.
        await ctx.worker.start_async()
    finally:
        reporter.cancel()
        await asyncio.gather(reporter, return_exceptions=True)
        runtime.close()


def preload():
    verify_release()
    from gpustack.ssl_context import make_ssl_context
    from gpustack.worker.worker import Worker  # noqa: F401

    from workersim import native_engine, native_files, native_hardware  # noqa: F401

    make_ssl_context()
    gc.collect()
    gc.freeze()


def child(config, spec, channel):
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    gc.enable()
    ctx = SimpleNamespace(
        config=config,
        spec=spec,
        ip=config.network.ip_for_slot(spec.slot),
        data_dir=Path(config.simulation.data_dir)
        / "native"
        / config.simulation.namespace
        / spec.name,
        worker=None,
        engines={},
    )
    try:
        asyncio.run(run_worker(ctx, channel))
    except (KeyboardInterrupt, asyncio.CancelledError):
        return 0
    except Exception as exc:
        # Pydantic exceptions can contain the registration token in their input.
        import traceback

        LOG.error(
            "%s failed (%s)\n%s",
            spec.name,
            type(exc).__name__,
            "".join(traceback.format_tb(exc.__traceback__)),
        )
        return 1
    return 0


class StatusHandler(BaseHTTPRequestHandler):
    timeout = 2

    def do_GET(self):
        if self.path != "/status":
            self.send_error(404)
            return
        payload = json.dumps(self.server.fleet.status()).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class NativeFleet:
    def __init__(self, config):
        self.config = config
        self.specs = config.workers()
        self.children = {}
        self.reports = {}
        self.stopping = False

    def status(self):
        now = time.monotonic()
        workers = []
        for pid, spec in self.children.items():
            ts, row = self.reports.get(pid, (0, {}))
            live = bool(row) and now - ts <= 15
            workers.append(
                dict(
                    pid=pid,
                    name=spec.name,
                    registered=False,
                    watch_connected=False,
                    file_watch_connected=False,
                    assignments=[],
                    watch_states={},
                )
                | row
                | {"online": live}
            )
        return dict(
            version=__version__,
            native=NATIVE_VERSION,
            git_commit=TARGET_COMMIT,
            target=len(self.specs),
            workers=workers,
        )

    def stop(self, *_):
        self.stopping = True

    def reap(self):
        while self.children:
            pid, code = os.waitpid(-1, os.WNOHANG)
            if not pid:
                break
            spec = self.children.pop(pid, None)
            self.reports.pop(pid, None)
            if spec and not self.stopping:
                rc = os.waitstatus_to_exitcode(code)
                raise RuntimeError(f"Native worker {spec.name} exited ({rc})")

    def shutdown(self):
        self.stop()
        for sig, timeout in ((signal.SIGTERM, 8), (signal.SIGKILL, 2)):
            for pid in self.children:
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    pass
            deadline = time.monotonic() + timeout
            while self.children and time.monotonic() < deadline:
                self.reap()
                time.sleep(0.05)

    def run(self):
        cfg = self.config
        if not os.environ.get(cfg.server.registration_token_env):
            raise RuntimeError(f"Set {cfg.server.registration_token_env} to a cluster token")
        gc.disable()
        preload()
        signal.signal(signal.SIGINT, self.stop)
        signal.signal(signal.SIGTERM, self.stop)
        rx, tx = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        tx.setblocking(False)
        address = ("127.0.0.1", cfg.network.control_port)
        with rx, tx, HTTPServer(address, StatusHandler) as server:
            server.fleet = self
            server.timeout = 1
            next_start = 0
            try:
                while not self.stopping:
                    self.reap()
                    waiting = sum(
                        not self.reports.get(pid, (0, {}))[1].get("registered")
                        for pid in self.children
                    )
                    if (
                        len(self.children) < len(self.specs)
                        and time.monotonic() >= next_start
                        and waiting < cfg.simulation.registration_concurrency
                    ):
                        spec = self.specs[len(self.children)]
                        pid = os.fork()
                        if not pid:
                            server.server_close()
                            rx.close()
                            rc = 1
                            try:
                                rc = child(cfg, spec, tx)
                            finally:
                                os._exit(rc)
                        self.children[pid] = spec
                        next_start = time.monotonic() + 1 / cfg.simulation.registration_rate
                    readable, _, _ = select.select([server, rx], [], [], 0.1)
                    if rx in readable:
                        row = json.loads(rx.recv(131072))
                        if row["pid"] in self.children:
                            self.reports[row["pid"]] = time.monotonic(), row
                    if server in readable:
                        server.handle_request()
            finally:
                self.shutdown()


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO)
    args, extra = parse(sys.argv[1:])
    if args.list_profiles:
        print(json.dumps(profiles_table()))
        return
    if extra not in ([], ["run"], ["validate"]) or not (args.config or args.server_url):
        raise SystemExit("Use --config FILE [run|validate] or --server-url URL with fleet options")
    cfg = build_config(args)
    if args.dry_run or extra == ["validate"]:
        print(json.dumps(describe(cfg), indent=2))
        return
    if args.token:
        os.environ[cfg.server.registration_token_env] = args.token
    NativeFleet(cfg).run()


if __name__ == "__main__":
    main()
