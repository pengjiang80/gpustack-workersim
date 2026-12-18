#!/usr/bin/env python3
"""Reproduce slow PD group scheduling on GPUStack v2.3.1 with 200 native simulated Workers.

Runs on one Linux Docker host (16 vCPU / 64 GB is enough) and needs only the Python
standard library, the Docker CLI and the images gpustack/gpustack:v2.3.1 and
workersim-native (built from gpustack-workersim's Dockerfile.native).

  up              Server + 200 x 8-GPU native Workers (6 GPU types, one IP per Worker)
  base            6 background models: 100 TP8 replicas on 800 of the 1,600 GPUs
  pd NAME         deploy one 5-prefill/3-decode PD model and time its group scheduling
  audit NAME      re-check a run's placement against the live API (double booking, moves)
  delete NAME     delete a model and wait until its GPUs are free
  server          recreate the Server on the same data (optionally with pdrepro_patch modes)
  down            remove containers, volumes, Worker IPs and credentials

Credentials stay in ~/.pd-repro (mode 0700, removed by 'down') and are never printed. Results are
written to --out (default ./results) without credentials.
"""

import argparse
import base64
import collections
import datetime
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
SERVER, SERVER_VOLUME = "gpustack", "gpustack-server"
FLEET, FLEET_VOLUME = "workersim", "workersim-data"
SERVER_IMAGE = "gpustack/gpustack:v2.3.1"
PORT = 8080
URL = f"http://127.0.0.1:{PORT}"
CLUSTER = "pd-repro"
CIDR = "10.250.0.0/22"
# Not /dev/shm: systemd-logind (RemoveIPC=yes) deletes a user's files there at logout.
SECRETS = Path(os.environ.get("PD_REPRO_SECRETS", Path.home() / ".pd-repro"))
SITE = "/usr/local/lib/python3.11/dist-packages"
FIXTURE = "/models/workersim-llama"  # tiny config-only model shipped in the native image
REPO = "deepseek-ai/DeepSeek-V4.1-Flash-1017"
TP8 = ["--tensor-parallel-size=8", "--gpu-memory-utilization=0.9"]
ROLES = {"prefill": 5, "decode": 3, "router": 1}
# pool label, Workers, WorkerSim profile, extra group options
GROUPS = [
    ("b300", 50, "b300-288gb", ""),
    ("h200", 50, "h20-141gb", "gpu-name=NVIDIA H200"),
    ("l40", 20, "l40s-48gb", "gpu-name=NVIDIA L40"),
    ("h100", 20, "h100-80gb", ""),
    ("rtx6000", 10, "rtx-pro-6000-96gb", ""),
    ("b200", 50, "b200-180gb", ""),
]
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def now():
    return datetime.datetime.now(datetime.timezone.utc)


def log(stage, **fields):
    print(json.dumps({"t": now().strftime("%H:%M:%S"), "stage": stage, **fields}), flush=True)


def docker(*args, check=True, capture=True, timeout=None):
    result = subprocess.run(
        ["docker", *args], text=True, capture_output=capture, timeout=timeout
    )
    if check and result.returncode:
        raise SystemExit(f"docker {args[0]} failed: {(result.stderr or '').strip()[-800:]}")
    return (result.stdout or "").strip()


def eventually(what, probe, timeout, interval=3):
    deadline, last = time.monotonic() + timeout, None
    while True:
        try:
            value = probe()
            if value:
                return value
        except (OSError, ValueError, KeyError, ApiError) as e:
            last = f"{type(e).__name__}: {e}"
        if time.monotonic() >= deadline:
            raise SystemExit(f"{what} timed out" + (f" ({last})" if last else ""))
        time.sleep(interval)


class ApiError(RuntimeError):
    pass


class Api:
    def __init__(self, auth):
        self.auth = auth

    def call(self, method, path, body=None, timeout=120):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(URL + path, data=data, method=method)
        request.add_header("Authorization", self.auth)
        request.add_header("Content-Type", "application/json")
        try:
            with OPENER.open(request, timeout=timeout) as response:
                text = response.read()
        except urllib.error.HTTPError as e:
            raise ApiError(f"{method} {path}: HTTP {e.code} {e.read()[:500]!r}") from None
        return json.loads(text) if text.strip() else None

    def items(self, path):
        result, page = [], 1
        sep = "&" if "?" in path else "?"
        while True:
            data = self.call("GET", f"{path}{sep}page={page}&perPage=100")
            result += data["items"]
            if page >= (data.get("pagination") or {}).get("totalPage", 1):
                return result
            page += 1


def secret(name, value=None):
    path = SECRETS / name
    if value is None:
        return path.read_text()
    SECRETS.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(value)
    return path


def admin_api():
    password = docker("exec", SERVER, "cat", "/var/lib/gpustack/initial_admin_password",
                      check=False)
    if not password:
        raise ValueError("initial admin password not written yet")
    return Api("Basic " + base64.b64encode(f"admin:{password}".encode()).decode())


def api():
    if not (SECRETS / "api_key").exists():
        key = admin_api().call("POST", "/v2/api-keys", {"name": f"pd-repro-{int(time.time())}"})
        secret("api_key", key["value"])
    return Api("Bearer " + secret("api_key"))


class Out:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def state(self):
        path = self.root / "state.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def save(self, name, data):
        (self.root / name).parent.mkdir(parents=True, exist_ok=True)
        (self.root / name).write_text(json.dumps(data, indent=2, default=str) + "\n")


def groups(scale):
    out = []
    for pool, count, profile, extra in GROUPS:
        n = max(1, round(count * scale))
        spec = f"{profile}:{n}x8,prefix={pool},label.pool={pool}" + (f",{extra}" if extra else "")
        out.append({"pool": pool, "workers": n, "replicas": max(1, n // 2), "spec": spec})
    return out


# ---------------------------------------------------------------- Server


def start_server(patch):
    docker("rm", "-f", SERVER, check=False)
    args = ["run", "-d", "--name", SERVER, "--restart", "unless-stopped",
            "-p", f"127.0.0.1:{PORT}:80", "-v", f"{SERVER_VOLUME}:/var/lib/gpustack"]
    if patch:
        args += ["-e", f"PDREPRO_PATCH={patch}",
                 "-v", f"{HERE / 'pdrepro_patch.py'}:{SITE}/pdrepro_patch.py:ro",
                 "-v", f"{HERE / 'pdrepro.pth'}:{SITE}/zz_pdrepro.pth:ro"]
    docker(*args, SERVER_IMAGE, "--disable-update-check")
    version = eventually("Server startup", lambda: admin_api().call("GET", "/version"), 600, 5)
    log("server", version=version.get("version"), git_commit=version.get("git_commit"),
        patch=patch or "none")
    return version


def wait_fleet(timeout):
    start = time.monotonic()
    result = subprocess.run(["docker", "exec", FLEET, "python", "-m", "workersim.native",
                             "wait", "--timeout", str(timeout)])
    if result.returncode:
        raise SystemExit("Workers did not become ready")
    return round(time.monotonic() - start, 1)


def container_usage():
    usage = {}
    stats = docker("stats", "--no-stream", "--format", "{{json .}}", SERVER, FLEET)
    for line in stats.splitlines():
        row = json.loads(line)
        usage[row["Name"]] = {"cpu": row["CPUPerc"], "mem": row["MemUsage"], "pids": row["PIDs"]}
    return usage


def cmd_up(args, out):
    if docker("ps", "-aq", "-f", f"name=^({SERVER}|{FLEET})$"):
        raise SystemExit(f"{SERVER} or {FLEET} already exists; run 'down' first")
    if not docker("images", "-q", SERVER_IMAGE):
        docker("pull", SERVER_IMAGE, capture=False)
    if not docker("images", "-q", args.fleet_image):
        raise SystemExit(f"Build {args.fleet_image} first (gpustack-workersim/Dockerfile.native)")
    plan = groups(args.scale)
    version = start_server(args.patch)
    admin = admin_api()
    clusters = [c for c in admin.items("/v2/clusters") if c["name"] == CLUSTER]
    cluster = clusters[0] if clusters else admin.call(
        "POST", "/v2/clusters", {"name": CLUSTER, "provider": "Docker"})
    token = admin.call("GET", f"/v2/clusters/{cluster['id']}/registration-token")["token"]
    shutil.rmtree(SECRETS, ignore_errors=True)
    key = api().auth.split(" ", 1)[1]
    env = secret("fleet.env", f"GPUSTACK_REGISTRATION_TOKEN={token}\nGPUSTACK_API_KEY={key}\n")
    fleet = ["run", "-d", "--name", FLEET, "--init", "--network", "host", "--privileged",
             "--ulimit", "nofile=65536:65536", "--env-file", str(env),
             "-v", f"{FLEET_VOLUME}:/data", args.fleet_image,
             "--server-url", URL, "--worker-ip-cidr", CIDR, "--data-dir", "/data"]
    for g in plan:
        fleet += ["--group", g["spec"]]
    started = time.monotonic()
    docker(*fleet)
    log("fleet", groups=[g["spec"] for g in plan])
    waited = wait_fleet(args.timeout)
    ready_s = round(time.monotonic() - started, 1)
    report = check_fleet(api(), cluster["id"], plan)
    state = {"cluster_id": cluster["id"], "server": version, "groups": plan,
             "fleet_image": args.fleet_image,
             "fleet_image_id": docker("image", "inspect", args.fleet_image, "--format", "{{.Id}}"),
             "server_image_id": docker("image", "inspect", SERVER_IMAGE, "--format", "{{.Id}}")}
    out.save("state.json", state)
    report.update(ready_s=ready_s, wait_s=waited, usage=container_usage(), uids=fleet_uids())
    out.save("fleet.json", report)
    log("ready", workers=report["workers"], gpus=report["gpus"], ips=report["distinct_ips"],
        ready_s=ready_s, uids=report["uids"])


def fleet_uids():
    rows = docker("top", FLEET, "-eo", "pid,uid,comm").splitlines()[1:]
    return dict(collections.Counter(r.split()[1] for r in rows if r.strip()))


def check_fleet(client, cluster_id, plan):
    workers = client.items(f"/v2/workers?cluster_id={cluster_id}")
    expected = {g["pool"]: g["workers"] for g in plan}
    pools = collections.Counter((w.get("labels") or {}).get("pool") for w in workers)
    assert len(workers) == sum(expected.values()), f"{len(workers)} Workers registered"
    assert all(w["state"] == "ready" for w in workers), "not every Worker is ready"
    assert dict(pools) == expected, f"pool labels {dict(pools)} != {expected}"
    network = ipaddress.ip_network(CIDR)
    ips = {w["ip"] for w in workers}
    assert len(ips) == len(workers) and all(ipaddress.ip_address(i) in network for i in ips)
    devices, kinds = set(), collections.Counter()
    for w in workers:
        gpus = w["status"]["gpu_devices"]
        assert len(gpus) == 8, (w["name"], len(gpus))
        devices.update((w["id"], d["index"]) for d in gpus)
        kinds.update(f"{d['name']} {d['memory']['total'] // 2**30}GiB" for d in gpus)
    return {"workers": len(workers), "gpus": len(devices), "distinct_ips": len(ips),
            "ports": sorted({w["port"] for w in workers}), "pools": dict(pools),
            "gpu_kinds": dict(kinds)}


# ---------------------------------------------------------------- models


def cards(rows):
    return {(i["worker_id"], g) for i in rows for g in i.get("gpu_indexes") or []}


def compact(rows):
    keys = ("id", "model_id", "name", "role", "group_id", "worker_id", "worker_name",
            "worker_ip", "gpu_indexes", "port", "state", "created_at", "updated_at")
    return [{k: i.get(k) for k in keys} for i in rows]


def cmd_base(args, out):
    state, client = out.state(), api()
    existing = {m["name"]: m for m in client.items("/v2/models")}
    ids, want = {}, {}
    for g in state["groups"]:
        name = "base-" + g["pool"]
        if name not in existing:
            body = {"name": name, "cluster_id": state["cluster_id"], "replicas": g["replicas"],
                    "source": "local_path", "local_path": FIXTURE, "backend": "vLLM",
                    "categories": ["llm"], "placement_strategy": "spread",
                    "backend_parameters": TP8, "worker_selector": {"pool": g["pool"]},
                    "env": {"GPUSTACK_MODEL_VRAM_CLAIM": str(8 * 1024**3),
                            "GPUSTACK_MODEL_RAM_CLAIM": str(1024**3)}}
            existing[name] = client.call("POST", "/v2/models", body)
        ids[existing[name]["id"]] = g["pool"]
        want[g["pool"]] = g["replicas"]
    total, start = sum(want.values()), time.monotonic()

    def converged():
        rows = [i for i in client.items("/v2/model-instances") if i["model_id"] in ids]
        states = collections.Counter(i["state"] for i in rows)
        log("base", states=dict(states), gpus=len(cards(rows)))
        if states.get("error"):
            raise SystemExit("background model error: " + next(
                i["state_message"] for i in rows if i["state"] == "error")[:300])
        return rows if states == {"running": total} else None

    rows = eventually("background models", converged, args.timeout, 10)
    by_pool = collections.Counter(ids[i["model_id"]] for i in rows)
    assert dict(by_pool) == want and len(cards(rows)) == total * 8
    assert all(i["worker_name"].startswith(ids[i["model_id"]] + "-") for i in rows)
    out.save("base.json", {"replicas": total, "gpus": len(cards(rows)), "by_pool": by_pool,
                           "running_s": round(time.monotonic() - start, 1),
                           "instances": compact(rows)})
    log("base-ready", replicas=total, gpus=len(cards(rows)))


def pd_body(cluster_id, name):
    return {"name": name, "cluster_id": cluster_id, "replicas": 1, "source": "huggingface",
            "huggingface_repo_id": REPO, "backend": "vLLM", "categories": ["llm"],
            "placement_strategy": "spread", "backend_parameters": TP8,
            "enable_model_route": True, "distributed_inference_across_workers": True,
            "disaggregation": {"mode": "vllm-nixl", "vendor": "nvidia", "readiness": "all"},
            "roles": [{"name": r, "replicas": n} for r, n in ROLES.items()]}


SQL = """SELECT json_build_object(
 'ready_workers', (SELECT count(*) FROM workers WHERE state='READY'),
 'pd_bound', (SELECT count(*) FROM model_instances WHERE model_id={mid} AND worker_id IS NOT NULL),
 'pd_states', (SELECT json_object_agg(state, n) FROM (SELECT state, count(*) n FROM model_instances
               WHERE model_id={mid} GROUP BY state) s),
 'connections', (SELECT count(*) FROM pg_stat_activity WHERE datname='gpustack'),
 'active', (SELECT count(*) FROM pg_stat_activity WHERE datname='gpustack' AND state='active'),
 'idle_in_transaction', (SELECT count(*) FROM pg_stat_activity
                         WHERE datname='gpustack' AND state='idle in transaction'),
 'max_transaction_s', (SELECT round(extract(epoch FROM max(now()-xact_start))::numeric, 1)
                       FROM pg_stat_activity WHERE datname='gpustack'))"""


def sampler(folder, model_id, t0, stop, interval):
    with (folder / "samples.jsonl").open("a", buffering=1) as f:
        while not stop.wait(interval):
            row = {"s": round(time.monotonic() - t0, 1)}
            try:
                row["db"] = json.loads(docker(
                    "exec", "-u", "postgres", SERVER, "psql", "-X", "-A", "-t", "-d", "gpustack",
                    "-c", SQL.format(mid=int(model_id)), timeout=30))
                row["usage"] = container_usage()
            except (subprocess.TimeoutExpired, ValueError, SystemExit) as e:
                row["error"] = str(e)[:200]
            f.write(json.dumps(row) + "\n")


def server_pid():
    rows = [r.split(None, 2) for r in docker("top", SERVER, "-eo", "pid,rss,args").splitlines()[1:]]
    rows = [r for r in rows if len(r) == 3 and "gpustack start" in r[2]]
    return max(rows, key=lambda r: int(r[1]))[0] if rows else None


def pyspy(folder, binary, offsets, t0, stop):
    pid = server_pid()
    for offset in offsets:
        if stop.wait(max(0, offset - (time.monotonic() - t0))) or not pid:
            return
        dump = subprocess.run(["sudo", "-n", binary, "dump", "--pid", pid], text=True,
                              capture_output=True, timeout=60)
        (folder / f"py-spy-{offset:04d}s.txt").write_text(dump.stdout + dump.stderr)


def cmd_pd(args, out):
    state, client = out.state(), api()
    folder = out.root / args.name
    if folder.exists() or any(m["name"] == args.name for m in client.items("/v2/models")):
        raise SystemExit(f"{args.name} already used; pick a new run name")
    folder.mkdir()
    base = [i for i in client.items("/v2/model-instances")]
    busy = cards(base)
    others = {i["model_id"] for i in base if not i["name"].startswith("base-")}
    if others:
        raise SystemExit(f"other models still have instances: {sorted(others)}; delete them first")
    env = json.loads(docker("inspect", SERVER, "--format", "{{json .Config.Env}}"))
    patch = next((e.split("=", 1)[1] for e in env if e.startswith("PDREPRO_PATCH=")), "")
    body = pd_body(state["cluster_id"], args.name)
    (folder / "request.json").write_text(json.dumps(body, indent=2) + "\n")
    result = {"name": args.name, "repo": REPO, "patch": patch or "none",
              "background_replicas": len(base), "background_gpus": len(busy)}
    stop = threading.Event()
    started = now()
    t0 = time.monotonic()
    model = client.call("POST", "/v2/models", body)
    result.update(model_id=model["id"], started_at=started.isoformat(),
                  post_s=round(time.monotonic() - t0, 2))
    threads = [threading.Thread(target=sampler, daemon=True,
                                args=(folder, model["id"], t0, stop, args.sample_every))]
    if args.py_spy:
        offsets = [int(x) for x in args.py_spy_at.split(",")]
        threads.append(threading.Thread(target=pyspy, daemon=True,
                                         args=(folder, args.py_spy, offsets, t0, stop)))
    for t in threads:
        t.start()
    log("pd", name=args.name, model_id=model["id"], patch=result["patch"])
    rows, last = [], None
    try:
        while (elapsed := time.monotonic() - t0) < args.timeout:
            try:
                rows = client.items(f"/v2/model-instances?model_id={model['id']}")
            except (OSError, ApiError) as e:
                log("poll", error=str(e)[:200])
                time.sleep(3)
                continue
            rows = [i for i in rows if i["model_id"] == model["id"]]
            gpu = [i for i in rows if i["role"] in ("prefill", "decode")]
            states = collections.Counter(i["state"] for i in rows)
            if len(gpu) == 8 and all(i["worker_id"] and i.get("gpu_indexes") for i in gpu):
                result.setdefault("scheduled_observed_s", round(elapsed, 1))
            if dict(states) != last:
                log("pd", s=round(elapsed, 1), states=dict(states))
                last = dict(states)
            if states.get("error") and "error" not in result:
                message = next(i["state_message"] for i in rows if i["state"] == "error")
                result["error"] = message[:500]
                break
            if "scheduled_observed_s" in result and (
                    not args.wait_running or states == {"running": sum(ROLES.values())}):
                if args.wait_running:
                    result["all_running_s"] = round(elapsed, 1)
                break
            time.sleep(2)
        else:
            result["timeout_s"] = args.timeout
        if args.settle and "scheduled_observed_s" in result:
            # Queue items left behind by the group solve run after the commit.
            log("settle", seconds=args.settle)
            time.sleep(args.settle)
            rows = [i for i in client.items(f"/v2/model-instances?model_id={model['id']}")
                    if i["model_id"] == model["id"]]
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=90)
    gpu = [i for i in rows if i["role"] in ("prefill", "decode")]
    result["pd_gpus"] = len(cards(gpu))
    result["overlap_with_background"] = len(cards(gpu) & busy)
    result["finished_at"] = now().isoformat()
    result.update(trace(args.name, started))
    (folder / "instances.json").write_text(json.dumps(compact(rows), indent=2) + "\n")
    result["integrity"] = integrity(client, args.name, result["bindings"])
    out.save(f"{args.name}/result.json", result)
    summary = {k: result.get(k) for k in (
        "patch", "scheduled_observed_s", "commit_s", "placed_s", "solves", "fences",
        "hf_config_reads", "pool_timeouts", "pd_gpus", "overlap_with_background",
        "moves", "guarded", "rebinds", "all_running_s", "error", "integrity")}
    log("pd-done", **summary)


def integrity(client, name, bindings):
    """Final placement versus the group commit: GPU double booking, moved members, pools."""
    rows = client.items("/v2/model-instances")
    held = collections.defaultdict(list)
    for i in rows:
        for g in i.get("gpu_indexes") or []:
            held[(i["worker_name"], g)].append(i["name"])
    double = collections.defaultdict(set)
    for (worker, _), names in held.items():
        if len(names) > 1:
            double[worker].update(names)
    committed = {b["instance"]: b["worker"] for b in bindings if "instance" in b}
    mine = [i for i in rows if i["name"].startswith(f"{name}-") and i["role"] != "router"]
    moved = [{"instance": i["name"], "from": committed[i["name"]], "to": i["worker_name"],
              "state": i["state"]}
             for i in mine if i["name"] in committed and committed[i["name"]] != i["worker_name"]]
    pools = collections.defaultdict(collections.Counter)
    for i in mine:
        pools[i["role"]][(i["worker_name"] or "-").rsplit("-", 1)[0]] += 1
    return {"double_booked": {w: sorted(n) for w, n in double.items()}, "moved": moved,
            "pools_by_role": {r: dict(c) for r, c in pools.items()}}


def cmd_audit(args, out):
    path = out.root / args.name / "result.json"
    result = json.loads(path.read_text())
    # Re-read the log while the Server that ran this model still holds it.
    result.update(trace(args.name, datetime.datetime.fromisoformat(result["started_at"])))
    result["integrity"] = integrity(api(), args.name, result["bindings"])
    out.save(f"{args.name}/result.json", result)
    log("audit", name=args.name, **result["integrity"])


LINE = re.compile(r"^(\S+) (.*)$")


def stamp(value):
    value = re.sub(r"(\.\d{6})\d+", r"\1", value)
    return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))


def trace(name, started):
    """Scheduler milestones from the Server log, relative to the POST."""
    n = re.escape(name)
    member = re.compile(rf"Scheduled group member ({n}-(prefill|decode)-\S+) \(role \2\) "
                        rf"to worker (\S+) gpu (\[[0-9, ]*\])")
    patterns = {
        "placed": re.compile(rf"Group {n} placed in "),
        "fenced_debug": re.compile(rf"Group placement was fenced .* model {n},"),
        "probe_fence": re.compile(rf"pdrepro fence: model {n} group "),
        "probe_fence_single": re.compile(rf"pdrepro fence: model {n} single-instance "),
        "probe_solve": re.compile(rf"pdrepro group solve: model {n} "),
        "probe_gate": re.compile(rf"pdrepro gate: model {n} "),
        "probe_move": re.compile(rf"pdrepro move: model {n} "),
        "probe_guard": re.compile(rf"pdrepro guard: model {n} "),
        "probe_rebind": re.compile(rf"pdrepro rebind: model {n} "),
    }
    counters = {
        "hf_config_reads": "Trying to get pretrained config from SourceEnum.HUGGING_FACE",
        "resource_claims": f"Calculated resource claim for model {REPO}",
        "pool_timeouts": "QueuePool limit",
        "heartbeat_flush_errors": "Error flushing heartbeats",
        "schedule_errors": "Failed to schedule model instance",
        "error_lines": " - ERROR - ",
    }
    counts = dict.fromkeys(counters, 0)
    events, bindings, hf_times = [], [], []
    proc = subprocess.Popen(["docker", "logs", "--timestamps", "--since", started.isoformat(),
                             SERVER], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace")
    for line in proc.stdout:
        match = LINE.match(line.rstrip("\n"))
        if not match:
            continue
        try:
            s = round((stamp(match[1]) - started).total_seconds(), 3)
        except ValueError:
            continue
        message = match[2]
        for key, needle in counters.items():
            if needle in message:
                counts[key] += 1
                if key == "hf_config_reads":
                    hf_times.append(s)
        if (m := member.search(message)) and len(bindings) < 8:
            bindings.append({"s": s, "instance": m[1], "role": m[2], "worker": m[3],
                             "gpus": json.loads(m[4])})
            continue
        for kind, pattern in patterns.items():
            if pattern.search(message):
                text = message.split(" - INFO - ", 1)[-1].split(" - DEBUG - ", 1)[-1]
                events.append({"s": s, "event": kind, **({"detail": text[:600]}
                                                         if kind.startswith("probe") else {})})
    proc.wait()
    placed = [e["s"] for e in events if e["event"] == "placed"]
    commit = bindings[-1]["s"] if len(bindings) == 8 else None
    cuts = placed + ([commit] if commit else [])
    return {"commit_s": commit, "placed_s": placed, "solves": len(placed),
            "fences": sum(e["event"] in ("fenced_debug", "probe_fence") for e in events),
            "moves": sum(e["event"] == "probe_move" for e in events),
            "guarded": sum(e["event"] == "probe_guard" for e in events),
            "rebinds": sum(e["event"] == "probe_rebind" for e in events),
            **counts, "hf_reads_by_cut": [sum(t <= c for t in hf_times) for c in cuts],
            "events": events, "bindings": bindings}


def cmd_delete(args, out):
    client = api()
    model = next((m for m in client.items("/v2/models") if m["name"] == args.name), None)
    if model:
        client.call("DELETE", f"/v2/models/{model['id']}")
        eventually("instance removal", lambda: not [
            i for i in client.items("/v2/model-instances") if i["model_id"] == model["id"]], 600, 5)
    log("deleted", name=args.name, existed=bool(model))


def cmd_server(args, out):
    started = time.monotonic()
    start_server(args.patch)
    waited = wait_fleet(args.timeout)
    client, state = api(), out.state()

    def base_running():
        rows = [i for i in client.items("/v2/model-instances") if i["name"].startswith("base-")]
        want = sum(g["replicas"] for g in state["groups"])
        return len(rows) == want and all(i["state"] == "running" for i in rows)

    if (out.root / "base.json").exists():
        eventually("background models after restart", base_running, args.timeout, 10)
    log("server-ready", patch=args.patch or "none", seconds=round(time.monotonic() - started, 1),
        fleet_wait_s=waited)


def cmd_down(args, out):
    if docker("ps", "-q", "-f", f"name=^{FLEET}$"):
        docker("exec", FLEET, "python", "-m", "workersim.native", "network-down", check=False)
    for name in (FLEET, SERVER):
        docker("rm", "-fv", name, check=False)
    for volume in (FLEET_VOLUME, SERVER_VOLUME):
        docker("volume", "rm", "-f", volume, check=False)
    shutil.rmtree(SECRETS, ignore_errors=True)
    log("down")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", default="results", help="results folder (no credentials)")
    sub = parser.add_subparsers(dest="command", required=True)
    up = sub.add_parser("up")
    up.add_argument("--fleet-image", default="workersim-native:v2.3.1")
    up.add_argument("--scale", type=float, default=1.0, help="Worker count multiplier")
    up.add_argument("--patch", default="", help="pdrepro_patch modes, e.g. probe")
    up.add_argument("--timeout", type=int, default=1800)
    base = sub.add_parser("base")
    base.add_argument("--timeout", type=int, default=1800)
    pd = sub.add_parser("pd")
    pd.add_argument("name")
    pd.add_argument("--timeout", type=int, default=3600)
    pd.add_argument("--wait-running", action="store_true",
                    help="after scheduling, also wait for all 9 instances to run")
    pd.add_argument("--sample-every", type=float, default=10)
    pd.add_argument("--py-spy", metavar="BIN", help="py-spy binary; dumps the Server stacks")
    pd.add_argument("--py-spy-at", default="30,90,150,300", help="seconds after the POST")
    pd.add_argument("--settle", type=int, default=120,
                    help="seconds to keep watching after scheduling before the integrity check")
    audit = sub.add_parser("audit")
    audit.add_argument("name")
    delete = sub.add_parser("delete")
    delete.add_argument("name")
    server = sub.add_parser("server")
    server.add_argument("--patch", default="", help="pdrepro_patch modes; empty = stock")
    server.add_argument("--timeout", type=int, default=1800)
    sub.add_parser("down")
    args = parser.parse_args()
    os.umask(0o077)
    out = Out(args.out)
    try:
        globals()["cmd_" + args.command.replace("-", "_")](args, out)
    except (ApiError, AssertionError) as e:
        raise SystemExit(f"{args.command} failed: {e}") from None


if __name__ == "__main__":
    sys.exit(main())
