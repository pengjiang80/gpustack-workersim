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
from workersim.native_ops import LabelSync
from workersim.quickstart import build_config, describe, parse, prepare_host, profiles_table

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
    # With per-Worker IPs every Worker binds its own address, so all of them use the
    # same ports, as separate machines do. On a shared IP each needs its own ports.
    offset = 0 if net.worker_ip_cidr else spec.slot
    return dict(
        data_dir=str(ctx.data_dir),
        server_url=ctx.config.server.url,
        worker_name=spec.name,
        worker_ip=ctx.ip,
        worker_ifname=getattr(ctx, "ifname", None) or "eth0",
        kv_transfer_ifname=spec.group.kv_transfer_ifname,
        advertise_address=ctx.ip if net.worker_ip_cidr else net.advertise_address,
        worker_port=net.api_port_base + offset,
        worker_metrics_port=net.metrics_port_base + offset,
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


def isolate_port_probe(ip):
    # GPUStack probes a port by binding 0.0.0.0, i.e. every address of the host.
    # Per-IP Workers share one network namespace, so that probe would also see
    # the other Workers' engines. Probe this Worker's own address and loopback.
    from gpustack.utils import network

    original = network._bind_probe

    def probe(port, host):
        if host != "0.0.0.0":
            return original(port, host)
        verdicts = [original(port, local) for local in (ip, "127.0.0.1")]
        if False in verdicts:
            return False
        return True if True in verdicts else None

    network._bind_probe = probe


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
    from gpustack.logging import setup_logging
    from gpustack.utils.network import get_ifname_by_ip_hostname
    from gpustack.worker.worker import Worker

    from workersim import native_engine, native_files, native_hardware

    ctx.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    # The interface that carries this Worker's IP, as the native CLI would detect it.
    ctx.ifname = get_ifname_by_ip_hostname(ctx.ip)
    native_hardware.install(ctx)
    native_files.install(ctx)
    runtime = native_engine.install(ctx)
    bind_exporter(ctx.ip)
    if ctx.config.network.worker_ip_cidr:
        isolate_port_probe(ctx.ip)
    token = os.environ.get(ctx.config.server.registration_token_env)
    if not token:
        raise RuntimeError("Missing cluster registration token")
    cfg = Config(token=token, **worker_options(ctx))
    set_global_config(cfg)
    setup_logging(cfg.debug)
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
    def __init__(self, config, api_key=None):
        self.config = config
        self.specs = config.workers()
        self.children = {}
        self.reports = {}
        self.stopping = False
        self.labels = LabelSync(config, api_key)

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
                | (row if live else {})
                | {
                    "online": live,
                    "labels": self.labels.state(row.get("worker_id"), spec.group.labels),
                }
            )
        return dict(
            version=__version__,
            native=NATIVE_VERSION,
            git_commit=TARGET_COMMIT,
            server_url=self.config.server.url,
            verify_ssl=self.config.server.verify_ssl,
            target=len(self.specs),
            labels_error=self.labels.error,
            workers=workers,
        )

    def sync_labels(self):
        error = self.labels.error
        self.labels.step(
            (row.get("worker_id"), self.children[pid].group.labels)
            for pid, (_, row) in self.reports.items()
            if row.get("registered") and pid in self.children
        )
        if self.labels.error and self.labels.error != error:
            LOG.warning("Worker labels not applied yet: %s", self.labels.error)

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
                    self.sync_labels()
            finally:
                self.shutdown()


OPS_COMMANDS = ("status", "wait", "network-down")


def ops(argv) -> int:
    """Commands for a running fleet: docker exec CONTAINER python -m workersim.native wait."""
    import argparse

    from workersim import host_network, native_ops

    p = argparse.ArgumentParser(prog="python -m workersim.native")
    sub = p.add_subparsers(dest="command", required=True)
    port = int(os.environ.get("WORKERSIM_CONTROL_PORT") or 20099)
    status = sub.add_parser("status", help="Print the supervisor's fleet status")
    wait = sub.add_parser(
        "wait",
        help="Exit 0 once every Worker is registered, watching and labelled, and (with "
             "GPUSTACK_API_KEY) ready on the Server; exit 1 on timeout",
    )
    for command in (status, wait):
        command.add_argument("--control-port", type=int, default=port,
                             help="Supervisor port (default $WORKERSIM_CONTROL_PORT or 20099)")
    wait.add_argument("--timeout", type=float, default=900, help="Seconds (default 900)")
    down = sub.add_parser("network-down", help="Remove the WorkerSim dummy interface")
    down.add_argument("--interface", default="workersim0")
    args = p.parse_args(argv)
    if args.command == "status":
        print(json.dumps(native_ops.fetch_status(args.control_port), indent=2))
        return 0
    if args.command == "wait":
        return native_ops.wait(
            args.control_port, args.timeout, os.environ.get("GPUSTACK_API_KEY"),
            out=lambda line: print(line, flush=True),
        )
    removed = host_network.teardown(args.interface)
    print(f"{args.interface}: {'removed' if removed else 'not present'}")
    return 0


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO)
    argv = sys.argv[1:]
    if argv == ["--version"]:
        verify_release()
        print(f"WorkerSim {__version__} / native GPUStack {NATIVE_VERSION} ({TARGET_COMMIT})")
        return
    if argv and argv[0] in OPS_COMMANDS:
        raise SystemExit(ops(argv))
    args, extra = parse(argv)
    if args.list_profiles:
        print(json.dumps(profiles_table()))
        return
    if extra not in ([], ["run"], ["validate"]) or not (args.config or args.server_url):
        raise SystemExit(
            "Use --config FILE [run|validate] or --server-url URL with fleet options, "
            f"or one of: {', '.join(OPS_COMMANDS)}"
        )
    cfg = build_config(args)
    summary = describe(cfg, native=True)
    if args.dry_run or extra == ["validate"]:
        print(json.dumps(summary, indent=2))
        return
    if args.token:
        os.environ[cfg.server.registration_token_env] = args.token
    if not os.environ.get(cfg.server.registration_token_env):
        raise SystemExit(f"Set {cfg.server.registration_token_env} to a cluster token")
    # Only the supervisor needs the admin key; keep it out of the Worker processes.
    api_key = os.environ.pop(cfg.server.api_key_env, None) or None
    if not api_key and any(group.labels for group in cfg.worker_groups):
        LOG.warning(
            "Native Workers register built-in labels only, as real ones do. Set %s to an "
            "admin API key to apply the group labels through the Server after registration.",
            cfg.server.api_key_env,
        )
    try:
        notes = prepare_host(cfg, reserve=not args.no_reserve_ports)
    except (OSError, RuntimeError, ValueError) as error:
        raise SystemExit(f"Host setup failed: {error}") from None
    for note in notes:
        LOG.info("%s", note)
    LOG.info("Starting native fleet as UID %s: %s", os.getuid(), json.dumps(summary))
    NativeFleet(cfg, api_key).run()


if __name__ == "__main__":
    main()
