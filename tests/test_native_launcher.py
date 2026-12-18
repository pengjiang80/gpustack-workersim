"""Supervisor checks that also run in the lightweight protocol CI environment."""

import json
import os
import sys
from types import SimpleNamespace

import pytest

from workersim import NATIVE_VERSION, TARGET_COMMIT, native, native_ops
from workersim.config import Config, WorkerGroup
from workersim.native_contract import WATCH_RESOURCES


def test_worker_listener_isolation(tmp_path):
    cfg = Config()
    a, b = cfg.workers()

    def opts(spec):
        return native.worker_options(
            SimpleNamespace(
                config=cfg,
                spec=spec,
                ip=cfg.network.ip_for_slot(spec.slot),
                data_dir=tmp_path / spec.name,
            )
        )

    left, right = opts(a), opts(b)
    assert left["worker_ip"] == right["worker_ip"]
    for key in ("worker_name", "worker_port", "worker_metrics_port", "data_dir"):
        assert left[key] != right[key]
    assert left["service_port_range"] == "40000-40019"
    assert right["service_port_range"] == "40020-40039"
    cfg.network.worker_ip_cidr = "127.252.0.0/24"
    assert opts(a)["advertise_address"] == "127.252.0.1"
    assert opts(b)["advertise_address"] == "127.252.0.2"
    # Like separate machines, Workers on their own IPs reuse the same ports.
    for key in ("service_port_range", "worker_port", "worker_metrics_port"):
        assert opts(a)[key] == opts(b)[key]
    assert opts(b)["worker_port"] == cfg.network.api_port_base


def test_status_reports_native_watches_and_expires(monkeypatch):
    cfg = Config()
    spec = cfg.workers()[0]
    client = SimpleNamespace(
        **{
            k.replace("-", "_"): SimpleNamespace(_watch_started=True)
            for k in WATCH_RESOURCES
        }
    )
    worker = SimpleNamespace(worker_id=lambda: 17, _clientset=client, token="private-test-data")
    ctx = SimpleNamespace(spec=spec, ip="127.0.0.1", engines={}, worker=worker)
    parent = native.NativeFleet(cfg)
    pid = os.getpid()
    parent.children[pid] = spec
    stamp = native.time.monotonic()
    parent.reports[pid] = stamp, native.snapshot(ctx)
    row = parent.status()["workers"][0]
    assert row["online"] and row["worker_id"] == 17 and row["registered"]
    assert row["watch_states"] == dict.fromkeys(WATCH_RESOURCES, True)
    assert "private-test-data" not in json.dumps(row)
    monkeypatch.setattr(native.time, "monotonic", lambda: stamp + 16)
    row = parent.status()["workers"][0]
    assert not row["online"] and not row["registered"] and not row["watch_connected"]


def test_release_check_fails_closed(tmp_path, monkeypatch):
    package = SimpleNamespace(
        __file__=str(tmp_path / "__init__.py"),
        __version__=NATIVE_VERSION,
        __git_commit__="0000000",
    )
    monkeypatch.setitem(sys.modules, "gpustack", package)
    with pytest.raises(RuntimeError, match="pinned"):
        native.verify_release()
    package.__git_commit__ = TARGET_COMMIT[:7]
    (tmp_path / "worker").mkdir()
    (tmp_path / "worker/worker.py").write_text("tampered")
    with pytest.raises(RuntimeError, match="worker/worker.py"):
        native.verify_release()


def test_requires_token_before_fork(monkeypatch):
    cfg = Config()
    monkeypatch.delenv(cfg.server.registration_token_env, raising=False)
    with pytest.raises(RuntimeError, match="cluster token"):
        native.NativeFleet(cfg).run()


@pytest.mark.skipif(sys.platform != "linux", reason="needs all of 127.0.0.0/8 to be local")
def test_per_ip_port_probe_ignores_other_workers(monkeypatch):
    import socket

    def bind_probe(port, host):
        try:
            with socket.socket() as s:
                s.bind((host, port))
            return True
        except OSError:
            return False

    def is_port_available(port, host):
        return all(network._bind_probe(port, h) for h in ("0.0.0.0", host))

    network = SimpleNamespace(_bind_probe=bind_probe)
    utils = SimpleNamespace(network=network)
    monkeypatch.setitem(sys.modules, "gpustack", SimpleNamespace(utils=utils))
    monkeypatch.setitem(sys.modules, "gpustack.utils", utils)
    monkeypatch.setitem(sys.modules, "gpustack.utils.network", network)
    native.isolate_port_probe("127.250.0.1")

    with socket.socket() as other:
        other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        other.bind(("127.250.0.2", 0))
        other.listen()
        port = other.getsockname()[1]
        assert is_port_available(port, "127.250.0.1")
    for holder in ("127.250.0.1", "0.0.0.0", "127.0.0.1"):
        with socket.socket() as own:
            own.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            own.bind((holder, 0))
            own.listen()
            assert not is_port_available(own.getsockname()[1], "127.250.0.1")


def labelled_fleet(api_key="admin-secret"):
    cfg = Config(worker_groups=[
        WorkerGroup(name_prefix="b300", count=3, labels={"pool": "b300"}),
        WorkerGroup(name_prefix="h100", count=1),
    ])
    parent = native.NativeFleet(cfg, api_key)
    for pid, spec in enumerate(cfg.workers(), 100):
        parent.children[pid] = spec
    return parent


def report(parent, pid, worker_id, **extra):
    row = dict(pid=pid, worker_id=worker_id, registered=True,
               watch_states=dict.fromkeys(WATCH_RESOURCES, True)) | extra
    parent.reports[pid] = native.time.monotonic(), row


def test_group_labels_are_applied_once_per_registered_worker():
    parent = labelled_fleet()
    posts = []

    def post(url, key, body, verify):
        posts.append((url, key, body))
        if len(posts) == 2:
            raise native_ops.urllib.error.URLError("connection refused")

    for pid, worker_id in ((100, 7), (101, 8), (103, 9)):
        report(parent, pid, worker_id)
    report(parent, 102, None, registered=False)
    assert parent.labels.step(
        ((r.get("worker_id"), parent.children[p].group.labels)
         for p, (_, r) in parent.reports.items() if r["registered"]), now=0, post=post)
    # Unlabelled groups and unregistered Workers are skipped; one batch per label set.
    assert posts == [("http://127.0.0.1:80/v2/workers/labels", "admin-secret",
                      {"worker_ids": [7, 8], "labels": {"pool": "b300"}})]
    states = {w["name"]: w["labels"] for w in parent.status()["workers"]}
    assert states == {"b300-001": "applied", "b300-002": "applied",
                      "b300-003": "pending", "h100-001": "none"}
    report(parent, 102, 10)
    targets = [(10, {"pool": "b300"}), (7, {"pool": "b300"})]
    assert not parent.labels.step(targets, now=1, post=post)  # throttled
    assert parent.labels.step(targets, now=5, post=post)
    assert parent.status()["labels_error"] == "label update failed: connection refused"
    assert parent.labels.step(targets, now=10, post=post)
    assert posts[-1][2]["worker_ids"] == [10] and parent.status()["labels_error"] is None
    assert "admin-secret" not in json.dumps(parent.status())


def test_wait_requires_supervisor_labels_and_server_ready():
    parent = labelled_fleet(api_key=None)
    for pid in parent.children:
        report(parent, pid, pid)
    status = parent.status()
    problems = native_ops.local_problems(status)
    assert problems == ["3 awaiting labels", "GPUSTACK_API_KEY is not set"]
    parent.labels.applied.update(parent.children)
    report(parent, 103, 103, watch_states={"model-instances": True, "model-files": False})
    assert native_ops.local_problems(parent.status()) == ["1 connecting watches"]
    report(parent, 103, 103)
    status = parent.status()
    assert native_ops.local_problems(status) == []

    pages = {1: [{"name": "b300-001", "state": "ready"}, {"name": "other", "state": "ready"}],
             2: [{"name": n, "state": s} for n, s in
                 (("b300-002", "ready"), ("b300-003", "ready"), ("h100-001", "not_ready"))]}
    seen = []

    def get(url, key, body, verify):
        seen.append(url)
        page = int(url.split("page=")[1].split("&")[0])
        return {"items": pages[page], "pagination": {"page": page, "totalPage": 2}}

    assert native_ops.server_problems(status, "k", get) == [
        "1 not ready on the Server (e.g. h100-001: not_ready)"
    ]
    assert seen[0] == "http://127.0.0.1:80/v2/workers?page=1&perPage=100"
    pages[2][2]["state"] = "ready"
    clock = iter(range(100))
    lines = []
    statuses = iter([OSError("refused"), status])

    def fetch(port):
        item = next(statuses)
        if isinstance(item, Exception):
            raise item
        return item

    code = native_ops.wait(20099, 60, "k", fetch=fetch, get=get, out=lines.append,
                           clock=lambda: next(clock), sleep=lambda _: None)
    assert code == 0 and lines == ["waiting: supervisor not answering: OSError: refused",
                                   "ready: 4 Workers"]
    lines.clear()
    code = native_ops.wait(20099, 3, None, fetch=lambda port: {"target": 2, "workers": []},
                           out=lines.append, clock=lambda: next(clock), sleep=lambda _: None)
    assert code == 1 and lines[-1] == "timed out: 0/2 Workers started"


def test_privilege_drop_explains_missing_capabilities(monkeypatch, tmp_path):
    from workersim import quickstart

    monkeypatch.setattr(quickstart, "is_root", lambda: True)

    def denied(*args):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(quickstart.os, "setgroups", denied, raising=False)
    monkeypatch.setattr(quickstart.os, "lchown", lambda *args: None)
    with pytest.raises(RuntimeError, match="--user 10001:10001"):
        quickstart.drop_privileges(str(tmp_path / "state"))
