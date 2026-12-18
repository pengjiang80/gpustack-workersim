"""End-to-end smoke test for native WorkerSim on a Linux Docker host (CI or a lab VM).

Starts a throwaway GPUStack v2.3.1 Server and a mixed native fleet, then checks that:
every Worker is ready with the requested GPUs and labels, the Workers' addresses match
the network mode, Worker processes run as UID 10001, and a model scheduled through the
Server reaches Running and answers through the Server's gateway.

Run from the repository root after building the image:
  docker build -f Dockerfile.native -t workersim-native:ci .
  python scripts/native_smoke.py --image workersim-native:ci                    # shared IP
  python scripts/native_smoke.py --image workersim-native:ci --worker-ip-cidr 10.250.0.0/24

Credentials stay in a mode-0600 env file on tmpfs and are never printed.
"""

import argparse
import base64
import ipaddress
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

SERVER = "workersim-smoke-server"
FLEET = "workersim-smoke"
CLUSTER = "workersim-smoke"
MODEL = "workersim-smoke-llm"
FIXTURE = "/models/workersim-llama"
# (group spec, pool label, workers, GPUs per Worker, device name, GiB per GPU)
GROUPS = (
    ("h100-80gb:2x8,label.pool=h100", "h100", 2, 8, "NVIDIA H100 80GB HBM3", 80),
    (
        "a100-40gb:1x4,gpu-name=NVIDIA GeForce RTX 3090,gpu-memory-gib=24,"
        "compute-capability=8.6,label.pool=rtx3090",
        "rtx3090",
        1,
        4,
        "NVIDIA GeForce RTX 3090",
        24,
    ),
    ("ascend-910b4-64gb:1,label.pool=npu", "npu", 1, 8, "Ascend 910B4", 64),
)


def log(stage, **fields):
    print(json.dumps({"stage": stage, **fields}), flush=True)


def docker(*args, check=True):
    result = subprocess.run(["docker", *args], capture_output=True, text=True, check=False)
    if check and result.returncode:
        raise RuntimeError(f"docker {args[0]} failed: {result.stderr.strip()[-500:]}")
    return result.stdout.strip()


class Api:
    def __init__(self, base):
        self.base = base
        self.auth = None

    def call(self, method, path, body=None, timeout=30):
        request = urllib.request.Request(
            self.base + path,
            data=None if body is None else json.dumps(body).encode(),
            method=method,
            headers={
                "Content-Type": "application/json",
                **({"Authorization": self.auth} if self.auth else {}),
            },
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = response.read()
        return json.loads(data) if data else None

    def items(self, path):
        rows, page = [], 1
        while True:
            sep = "&" if "?" in path else "?"
            data = self.call("GET", f"{path}{sep}page={page}&perPage=100")
            rows += data["items"]
            if page >= data["pagination"]["totalPage"]:
                return rows
            page += 1


def eventually(what, check, timeout, interval=3):
    deadline = time.monotonic() + timeout
    last = None
    while True:
        try:
            value = check()
            if value:
                return value
        except (OSError, ValueError, KeyError, RuntimeError) as error:
            last = f"{type(error).__name__}: {error}"
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{what} timed out" + (f" ({last})" if last else ""))
        time.sleep(interval)


def start_server(args, api):
    docker("rm", "-fv", SERVER, check=False)
    docker("volume", "rm", "-f", SERVER, check=False)
    docker(
        "run",
        "-d",
        "--name",
        SERVER,
        "-p",
        f"127.0.0.1:{args.server_port}:80",
        "-v",
        f"{SERVER}:/var/lib/gpustack",
        args.server_image,
        "--disable-update-check",
    )

    def login():
        password = docker("exec", SERVER, "cat", "/var/lib/gpustack/initial_admin_password")
        api.auth = "Basic " + base64.b64encode(f"admin:{password}".encode()).decode()
        return api.call("GET", "/version")

    version = eventually("Server startup", login, 300)
    log("server", version=version.get("version"), git_commit=version.get("git_commit"))
    cluster = api.call("POST", "/v2/clusters", {"name": CLUSTER, "provider": "Docker"})
    token = api.call("GET", f"/v2/clusters/{cluster['id']}/registration-token")["token"]
    key = api.call("POST", "/v2/api-keys", {"name": "workersim-smoke"})["value"]
    api.auth = "Bearer " + key  # the OpenAI-compatible gateway needs an API key
    return cluster["id"], token, key


def start_fleet(args, token, key, worker_ip):
    docker("rm", "-fv", FLEET, check=False)
    command = [
        "run",
        "-d",
        "--name",
        FLEET,
        "--init",
        "--network",
        "host",
        "--ulimit",
        "nofile=65536:65536",
    ]
    if args.worker_ip_cidr:
        command.append("--privileged")
    shm = "/dev/shm" if os.path.isdir("/dev/shm") else None
    with tempfile.NamedTemporaryFile("w", dir=shm, prefix="workersim-smoke-") as env:
        os.chmod(env.name, 0o600)
        env.write(f"GPUSTACK_REGISTRATION_TOKEN={token}\nGPUSTACK_API_KEY={key}\n")
        env.flush()
        command += [
            "--env-file",
            env.name,
            args.image,
            "--server-url",
            f"http://127.0.0.1:{args.server_port}",
            "--worker-ip",
            worker_ip,
            "--worker-name",
            "smoke",
        ]
        for spec, *_ in GROUPS:
            command += ["--group", spec]
        if args.worker_ip_cidr:
            command += ["--worker-ip-cidr", args.worker_ip_cidr]
        docker(*command)


def check_workers(api, cluster_id, args, worker_ip):
    workers = api.items(f"/v2/workers?cluster_id={cluster_id}")
    expected = sum(count for _, _, count, *_ in GROUPS)
    assert len(workers) == expected, f"{len(workers)} Workers registered, expected {expected}"
    assert all(w["state"] == "ready" for w in workers), [(w["name"], w["state"]) for w in workers]
    for _, pool, count, gpus, name, gib in GROUPS:
        members = [w for w in workers if (w.get("labels") or {}).get("pool") == pool]
        assert len(members) == count, f"pool={pool}: {len(members)} labelled, expected {count}"
        for worker in members:
            devices = worker["status"]["gpu_devices"]
            assert len(devices) == gpus, (worker["name"], len(devices))
            assert {(d["name"], d["memory"]["total"]) for d in devices} == {(name, gib * 2**30)}
    rtx = next(w for w in workers if w["labels"].get("pool") == "rtx3090")
    assert rtx["status"]["gpu_devices"][0]["compute_capability"] == "8.6"
    ips = {w["name"]: w["ip"] for w in workers}
    if args.worker_ip_cidr:
        network = ipaddress.ip_network(args.worker_ip_cidr)
        assert len(set(ips.values())) == len(ips), ips
        assert all(ipaddress.ip_address(ip) in network for ip in ips.values()), ips
        assert len({w["port"] for w in workers}) == 1, "per-IP Workers share one API port"
        assert {w.get("ifname") for w in workers} == {"workersim0"}
    else:
        assert set(ips.values()) == {worker_ip}, ips
        assert len({w["port"] for w in workers}) == len(workers)
    log(
        "workers",
        count=len(workers),
        ips=sorted(set(ips.values())),
        ports=sorted({w["port"] for w in workers}),
        labels=sorted({w["labels"].get("pool") for w in workers}),
    )
    return workers


def check_processes():
    rows = docker("top", FLEET, "-eo", "pid,uid,args").splitlines()[1:]
    # docker-init stays PID 1 as root; the supervisor and every Worker must be UID 10001.
    workers = [r.split(None, 2) for r in rows]
    workers = [w for w in workers if w[2].startswith("python -m workersim.native")]
    expected = 1 + sum(count for _, _, count, *_ in GROUPS)
    assert len(workers) == expected, f"{len(workers)} processes, expected {expected}"
    assert {uid for _, uid, _ in workers} == {"10001"}, workers
    log("processes", count=len(workers), uid=10001)


def check_model(api, cluster_id, workers):
    model = api.call(
        "POST",
        "/v2/models",
        {
            "name": MODEL,
            "cluster_id": cluster_id,
            "replicas": 2,
            "source": "local_path",
            "local_path": FIXTURE,
            "source_id": FIXTURE,
            "backend": "vLLM",
            "categories": ["llm"],
            "placement_strategy": "spread",
            "backend_parameters": ["--tensor-parallel-size=8"],
            "worker_selector": {"pool": "h100"},
            "enable_model_route": True,  # expose it through the gateway, as the UI does
        },
    )

    def running():
        rows = api.items(f"/v2/model-instances?model_id={model['id']}")
        return rows if len(rows) == 2 and all(r["state"] == "running" for r in rows) else None

    instances = eventually("Model instances running", running, 300)
    by_name = {w["name"]: w for w in workers}
    pool = {w["name"] for w in workers if w["labels"].get("pool") == "h100"}
    assert {i["worker_name"] for i in instances} == pool, instances
    assert all(i["worker_ip"] == by_name[i["worker_name"]]["ip"] for i in instances)
    reply = eventually(
        "Gateway reply",
        lambda: api.call(
            "POST",
            "/v1/chat/completions",
            {
                "model": MODEL,
                "messages": [{"role": "user", "content": "smoke"}],
                "max_tokens": 8,
            },
        ),
        60,
    )
    assert reply.get("choices"), reply
    log(
        "model",
        instances=[(i["worker_name"], i["worker_ip"], i["port"]) for i in instances],
        gateway="ok",
    )


def cleanup(args):
    if args.worker_ip_cidr:
        docker("exec", FLEET, "python", "-m", "workersim.native", "network-down", check=False)
    for name in (FLEET, SERVER):
        # -v also drops the anonymous volume from the image's VOLUME /var/lib/gpustack.
        docker("rm", "-fv", name, check=False)
    docker("volume", "rm", "-f", SERVER, check=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--image", default="workersim-native:ci")
    parser.add_argument("--server-image", default="gpustack/gpustack:v2.3.1")
    parser.add_argument("--server-port", type=int, default=18080)
    parser.add_argument("--worker-ip-cidr", help="Per-Worker IP mode, e.g. 10.250.0.0/24")
    parser.add_argument("--timeout", type=int, default=420, help="Fleet readiness timeout")
    parser.add_argument("--keep", action="store_true", help="Leave the containers running")
    args = parser.parse_args()
    api = Api(f"http://127.0.0.1:{args.server_port}")
    # The bridge gateway is a host address the Server container can reach.
    gateway = docker(
        "network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Gateway}}"
    )
    ok = False
    try:
        cluster_id, token, key = start_server(args, api)
        start_fleet(args, token, key, gateway)
        log(
            "fleet",
            mode="per-ip" if args.worker_ip_cidr else "shared-ip",
            groups=[spec for spec, *_ in GROUPS],
        )
        wait = subprocess.run(
            [
                "docker",
                "exec",
                FLEET,
                "python",
                "-m",
                "workersim.native",
                "wait",
                "--timeout",
                str(args.timeout),
            ],
            check=False,
        )
        if wait.returncode:
            raise RuntimeError("Fleet did not become ready")
        workers = check_workers(api, cluster_id, args, gateway)
        check_processes()
        check_model(api, cluster_id, workers)
        ok = True
        log("passed")
    except (AssertionError, RuntimeError, TimeoutError, urllib.error.URLError) as error:
        log("failed", error=f"{type(error).__name__}: {error}"[:2000])
        subprocess.run(["docker", "logs", "--tail", "80", FLEET], check=False)
    finally:
        if not args.keep:
            cleanup(args)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
