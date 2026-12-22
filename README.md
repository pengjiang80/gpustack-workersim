# GPUStack WorkerSim

[![CI](https://github.com/pengjiang80/gpustack-workersim/actions/workflows/ci.yml/badge.svg)](https://github.com/pengjiang80/gpustack-workersim/actions/workflows/ci.yml)
[![Docker Hub](https://img.shields.io/badge/Docker%20Hub-gpustack%2Fworkersim-2496ED?logo=docker)](https://hub.docker.com/r/gpustack/workersim)

**Add hundreds of simulated GPU workers to a real GPUStack cluster, on a CPU-only machine.**

WorkerSim registers virtual Workers with an unmodified GPUStack Server. The Server
makes real placement decisions. Hardware, model downloads and inference are simulated.

[中文说明](README.zh-CN.md) · [Releases](https://github.com/pengjiang80/gpustack-workersim/releases)

## GPUStack dev protocol image

The `dev` tag targets GPUStack `63be4bf` (`v0.0.0`) with PD execution schema 1.
On a Linux AMD64 host, pull the image and check the fleet configuration.

```bash
docker pull gpustack/workersim:dev
docker run --rm --network none gpustack/workersim:dev \
  --server-url http://localhost:8080 --worker-ip 127.0.0.1 \
  --workers 20 --profile h20-141gb --dry-run
```

To build locally, run `docker build --build-arg WORKERSIM_GPUSTACK_DEV=1 -t gpustack/workersim:dev .`.
Maintainers can publish just this tag by selecting `dev_only` in the **Publish Docker image**
workflow. Leave `source_tag` empty and `update_latest` unchecked.

Use the protocol-mode launch options below. To keep existing Worker identities,
reuse the same Server URL, Worker name prefix, fleet namespace and data volume.
Only one container may own the fleet at a time. For each bound P/D instance the
simulator reads the Server's saved role configuration and port declarations.
It simulates managed vLLM and SGLang P/D, including NIXL. E/P/D, custom Routers
and Motor are unsupported. The default build still targets GPUStack v2.3.1.

The dev image reports host, filesystem and GPU metrics for cluster, Worker
and model resource charts using the registered Worker UUID and the owner
verified by the Server. It suppresses these metrics if ownership is unknown.
Engine metrics reflect simulated load. Ingress latency needs requests through
the gateway, including streaming requests for time to first token.

## Native Workers for scheduling tests (recommended)

Use this mode to reproduce scheduling delays or test prefill/decode (PD) placement on
GPUStack **v2.3.1**. Each Worker runs the release's own registration, heartbeat, watch
and reporting code in a separate process. GPUs, downloads and inference engines are
simulated. One container runs the whole fleet on a private Linux amd64 Docker host.
Use an isolated test cluster.

**1. Pull the image.** Native mode has its own tag, `0.1.6-native`.

```bash
docker pull gpustack/workersim:0.1.6-native
```

To build it from source instead, run
`docker build -f Dockerfile.native -t gpustack/workersim:0.1.6-native .` in the repository root.

**2. Daily test: two Workers on a shared IP.** Set `SERVER_URL` to the Server root URL,
`WORKER_IP` to a private IPv4 address on this host reachable from the Server, and export
the cluster's `GPUSTACK_REGISTRATION_TOKEN`. The container runs unprivileged as UID 10001.

```bash
docker run -d --name workersim-native --init --network host --user 10001:10001 \
  --cap-drop ALL --security-opt no-new-privileges --ulimit nofile=65536:65536 \
  -e GPUSTACK_REGISTRATION_TOKEN -v workersim-native-data:/data \
  gpustack/workersim:0.1.6-native --server-url "$SERVER_URL" --worker-ip "$WORKER_IP" \
  --worker-name lab-h100 --workers 2 --profile h100-80gb --gpus-per-worker 8 \
  --data-dir /data --model-port-start 23000
docker exec workersim-native python -m workersim.native wait --timeout 600
```

`wait` exits 0 once every Worker is registered and all its watches are connected.
With `GPUSTACK_API_KEY` set (an admin API key), it also requires each Worker to be
**Ready** on the Server.

**3. Scheduling stress test: mixed GPUs, one IP per Worker.** Real Workers on different
hosts all use the same ports. `--worker-ip-cidr` gives each Worker its own address from a
private subnet (up to 1,000 Workers), so every Worker reports the same ports, for example
`10.250.0.1:20100` and `10.250.0.2:20100`. Also export an admin `GPUSTACK_API_KEY`: the
container applies group labels through the Server API, as real Workers register only
built-in labels.

```bash
docker run -d --name workersim-native --init --network host --privileged \
  --ulimit nofile=65536:65536 -e GPUSTACK_REGISTRATION_TOKEN -e GPUSTACK_API_KEY \
  -v workersim-native-data:/data gpustack/workersim:0.1.6-native \
  --server-url "$SERVER_URL" --worker-ip-cidr 10.250.0.0/22 --data-dir /data \
  --group b300-288gb:50x8,prefix=b300,label.pool=b300 \
  --group "h20-141gb:50x8,prefix=h200,gpu-name=NVIDIA H200,label.pool=h200" \
  --group b200-180gb:50x8,prefix=b200,label.pool=b200 \
  --group "rtx4090-24gb:4x2,prefix=rtx5090,gpu-name=NVIDIA GeForce RTX 5090,gpu-memory-gib=32,compute-capability=12.0,arch-family=Blackwell,label.pool=rtx5090"
docker exec workersim-native python -m workersim.native wait --timeout 900
```

- Each `--group PROFILE:WORKERSxGPUS,KEY=VALUE,...` adds one hardware type.
  `gpu-name`, `gpu-memory-gib`, `compute-capability`, `arch-family`, `driver-version` and
  `runtime-version` adjust the card, and `label.KEY=VALUE` adds a Worker label for
  `worker_selector`. `docker run --rm gpustack/workersim:0.1.6-native --list-profiles` prints
  the presets. To preview a fleet without a token, run the same arguments with
  `docker run --rm --network none` and append `--dry-run`.
- Plan about 60 MiB of RAM per Worker (200 Workers used 12.1 GiB).
- At startup, still as root, the container adds the missing `/32` aliases on a dummy
  interface `workersim0` that WorkerSim owns and reserves the listener ports. Then it
  switches to UID 10001 before any Worker starts. `--cap-add NET_ADMIN` instead of
  `--privileged` adds the aliases but cannot reserve ports.
- A Server on the same host reaches the aliases directly, including from a bridged
  container. A Server on another host needs a route:
  `ip route add 10.250.0.0/22 via <fleet-host-ip>`. Cloud networks may also need a VPC route
  or source/destination checking disabled.
- The aliases do not survive a reboot. They are re-added when the container starts.

**4. Inspect and tear down.**

```bash
docker exec workersim-native python -m workersim.native status           # per-Worker details
docker rm -fv workersim-native
docker run --rm --network host --cap-add NET_ADMIN gpustack/workersim:0.1.6-native network-down
docker volume rm workersim-native-data                                     # for a clean start
```

`network-down` removes the per-Worker IPs and is needed only after step 3.
The [native Worker guide](docs/native-worker.md) covers network isolation, port ranges,
YAML configuration, capacity planning and supported PD layouts.

**5. CI and examples.** [`scripts/native_smoke.py`](scripts/native_smoke.py) is the
end-to-end check that CI runs ([native.yml](.github/workflows/native.yml)). Run it from a
clone of this repository on any Linux Docker host. It starts a throwaway Server and a
mixed fleet, waits for readiness, checks GPUs, labels and IPs, schedules a model and
calls the gateway, then removes everything.

```bash
python3 scripts/native_smoke.py --image gpustack/workersim:0.1.6-native
python3 scripts/native_smoke.py --image gpustack/workersim:0.1.6-native --worker-ip-cidr 10.250.0.0/24
```

[`examples/pd-scheduling`](examples/pd-scheduling/) times a 5-prefill / 3-decode PD
deployment on 200 Workers with background load, end to end on one host.

## Quick start

The rest of this README covers **protocol mode** (`gpustack/workersim:0.1.6`).
It runs a lightweight implementation of the Worker protocol in one process and keeps
the existing CLI, Compose setup, `/scale` and `/fault` controls.

You need a GPUStack **2.3.1** Server and a Linux amd64 host with Docker.

**1.** In GPUStack, open **Clusters → Add Worker** and copy the command. It looks like:

```bash
sudo docker run -d --name gpustack-worker \
  -e "GPUSTACK_RUNTIME_DEPLOY_MIRRORED_NAME=gpustack-worker" \
  -e "GPUSTACK_TOKEN=<cluster-token>" \
  --restart=unless-stopped --privileged --network=host \
  --volume /var/run/docker.sock:/var/run/docker.sock \
  --volume gpustack-data:/var/lib/gpustack \
  --runtime nvidia \
  gpustack/gpustack:v2.3.1 \
  --server-url http://<server> --worker-ip <host-ip>
```

**2.** Make three changes:

- replace the image with `gpustack/workersim:0.1.6`;
- delete `--runtime nvidia` (and `--device /dev/infiniband` if present);
- add how many Workers you want and their hardware at the end.

```bash
sudo docker run -d --name workersim \
  -e "GPUSTACK_TOKEN=<cluster-token>" \
  --restart=unless-stopped --privileged --network=host \
  --volume gpustack-data:/var/lib/gpustack \
  gpustack/workersim:0.1.6 \
  --server-url http://<server> --worker-ip <host-ip> \
  --workers 20 --profile h100-80gb
```

**3.** Open the cluster in the UI. Twenty Workers named `<hostname>-sim-001` … `-020`
become **Ready**, each with eight H100 cards. Deploy models as usual.

```bash
docker logs -f workersim                    # startup and errors
curl -s http://127.0.0.1:20099/status       # fleet status
```

## Choose Workers and hardware

| Option | Default | Meaning |
|---|---|---|
| `--workers N` | `1` | Number of Workers (up to 1000 per container). |
| `--profile NAME` | `h100-80gb` | Hardware preset, see below. |
| `--gpus-per-worker N` | from preset | Cards per Worker. |
| `--gpu-name TEXT` | from preset | Device name shown in GPUStack. |
| `--gpu-memory-gib N` | from preset | Memory per card. |
| `--cpu-cores N` · `--memory-gib N` · `--disk-gib N` | from preset | Host CPU threads, RAM, disk. |
| `--label KEY=VALUE` | — | Worker label; repeat for more. |
| `--worker-name PREFIX` | `<hostname>-sim` | Name prefix: `PREFIX-001`, `PREFIX-002`, … |
| `--model-rps N` | `2` | Fake background requests/s per running model (`0` = idle). |
| `--dry-run` | — | Show what would start, then exit. |

| Preset | Device | Memory/card | Generation · compute capability | Cards | CPU | RAM | Disk |
|---|---|---:|---|---:|---:|---:|---:|
| `b300-288gb` | NVIDIA B300 | 288 GiB | Blackwell 10.3 | 8 | 224 | 2048 GiB | 8192 GiB |
| `b200-180gb` | NVIDIA B200 | 180 GiB | Blackwell 10.0 | 8 | 224 | 2048 GiB | 8192 GiB |
| `rtx-pro-6000-96gb` | NVIDIA RTX PRO 6000 Blackwell Server Edition | 96 GiB | Blackwell 12.0 | 8 | 128 | 1024 GiB | 4096 GiB |
| `rtx5090-32gb` | NVIDIA GeForce RTX 5090 | 32 GiB | Blackwell 12.0 | 8 | 64 | 512 GiB | 2048 GiB |
| `h20-141gb` | NVIDIA H20 | 141 GiB | Hopper 9.0 | 8 | 192 | 2048 GiB | 8192 GiB |
| `h20-96gb` | NVIDIA H20 | 96 GiB | Hopper 9.0 | 8 | 192 | 2048 GiB | 8192 GiB |
| `h100-80gb` | NVIDIA H100 80GB HBM3 | 80 GiB | Hopper 9.0 | 8 | 224 | 2048 GiB | 8192 GiB |
| `l40s-48gb` | NVIDIA L40S | 48 GiB | Ada 8.9 | 8 | 128 | 1024 GiB | 4096 GiB |
| `rtx4090-24gb` | NVIDIA GeForce RTX 4090 | 24 GiB | Ada 8.9 | 8 | 64 | 512 GiB | 2048 GiB |
| `a800-80gb` | NVIDIA A800-SXM4-80GB | 80 GiB | Ampere 8.0 | 8 | 128 | 1024 GiB | 4096 GiB |
| `a100-40gb` | NVIDIA A100-SXM4-40GB | 40 GiB | Ampere 8.0 | 8 | 128 | 1024 GiB | 4096 GiB |
| `v100-32gb` | Tesla V100-SXM2-32GB | 32 GiB | Volta 7.0 | 8 | 96 | 768 GiB | 2048 GiB |
| `t4-16gb` | Tesla T4 | 16 GiB | Turing 7.5 | 4 | 48 | 256 GiB | 1024 GiB |
| `ascend-a3-64gb` | Ascend 910C (Atlas A3) | 64 GiB | Ascend A3 (CANN) | 16 | 192 | 2048 GiB | 8192 GiB |
| `ascend-910b4-64gb` | Ascend 910B4 | 64 GiB | Ascend 910B (CANN) | 8 | 192 | 1536 GiB | 4096 GiB |

Run `--list-profiles` to print them from the image. Presets differ in per-card memory and
generation, which is what the Scheduler compares; cards that would behave identically are
not duplicated, so use `--gpu-name` to relabel one (for example an H200 as an H20 141 GiB).
`ascend-a3-64gb` has two dies per card, reported as 16 devices on 8 cards, like `npu-smi`.

**Mixed fleet:** repeat `--group` instead of `--workers`/`--profile`. A group may start
with `PROFILE[:WORKERS[xGPUS]]`. Without it, `workers` defaults to 1.

```bash
  --group b300-288gb:10x4,label.pool=b300 \
  --group workers=3,profile=ascend-910b4-64gb
```

Group keys: `workers`, `profile`, `gpus`, `prefix`, `gpu-name`, `gpu-memory-gib`,
`compute-capability`, `arch-family`, `driver-version`, `runtime-version`, `cpu-cores`,
`memory-gib`, `disk-gib`, `nvlink-domain-workers`, `kv-transfer-ifname`, and
`label.KEY=VALUE`. Group labels override global `--label` values with the same key.

**Environment variables:** fleet options also work as `-e WORKERSIM_<OPTION>`, for example
`-e WORKERSIM_WORKERS=20 -e WORKERSIM_PROFILE=b300-288gb`. Groups:
`-e WORKERSIM_GROUPS="workers=10,profile=b300-288gb;workers=3,profile=ascend-910b4-64gb"`.

## What gets simulated

- **Workers:** registration, heartbeats, status, labels and persistent identities.
- **Hardware:** GPUs/NPUs with usage, memory, temperature and power that follow the
  deployed models.
- **Deployments:** real scheduling results go through initializing → starting → running;
  replicas, multi-Worker, and PD (prefill/decode/router) layouts are supported.
- **Model files:** download progress and Ready state, without downloading anything.
- **APIs:** chat (incl. streaming), embeddings, rerank, transcription and speech return
  fixed synthetic responses through the normal GPUStack gateway.
- **Metrics:** Worker and model metrics in GPUStack's native format for Prometheus/Grafana.
- **Server load:** models the watches, requests and reporting intervals of 2.3.1 Workers.

Nothing is computed: no inference, no GPU kernels, no weight downloads. Throughput,
latency and utilization numbers are synthetic and are not benchmarks.

---

## Advanced usage

### Notes on the docker command

- `--privileged` is optional. With it, WorkerSim reserves its ports on the host at each
  start (recommended above ~50 Workers), then runs as an unprivileged user.
- `--network=host` is required: GPUStack and Prometheus connect to the Workers' ports.
- `GPUSTACK_TOKEN`, `--server-url`, `--worker-ip`, `--advertise-address`, `--worker-port`
  and `--worker-metrics-port` work as on a real Worker. Other GPUStack flags are ignored,
  and the Docker socket is not used.
- Worker identities are kept in the `gpustack-data` volume (in `workersim/`). Keep the
  volume to keep the same Workers after a restart.
- To run a second WorkerSim container on the same host, give it its own volume and
  separate ports, e.g. `--worker-port 20600 --worker-metrics-port 20700
  --model-port-start 44000` (the control port then defaults to 20599; override it with
  `--control-port`). Port ranges must not overlap with the first container's.

### Fault and scale tests

The fleet control API listens on `127.0.0.1:20099` on the host.

```bash
# Take Workers offline: keep only the first 5 online
curl -X POST http://127.0.0.1:20099/scale -H 'Content-Type: application/json' -d '{"count": 5}'

# Make a model instance fail (it is restarted with backoff, as on a real Worker)
curl -X POST http://127.0.0.1:20099/fault -H 'Content-Type: application/json' \
  -d '{"worker": "<worker-name>", "instance_id": 10, "action": "fail-instance"}'
```

Offline Workers show as unavailable after GPUStack's heartbeat grace period.

### YAML configuration and Compose

For repeatable setups, describe the fleet in a file. Flags can be combined with
`--config`; flags win.

```yaml
server:
  url: http://10.0.0.5
network:
  worker_ip: 10.0.0.9
  advertise_address: 10.0.0.9
worker_groups:
  - name_prefix: sim-b300
    count: 10
    gpu_profile: b300-288gb
    gpu_count: 8
    cpu_cores: 192
    memory_gib: 2048
    disk_gib: 8192
    labels: {rack: a}
```

Start it with Compose: edit [`configs/docker.yaml`](configs/docker.yaml), then

```bash
export GPUSTACK_REGISTRATION_TOKEN='<cluster-token>'
docker compose up -d --no-build
```

More examples: [mixed GPU/NPU](configs/custom-gpu.yaml), [50 Workers](configs/fleet-50.yaml),
[100 B300 Workers](configs/fleet-100-b300.yaml), [1000 B300 Workers](configs/fleet-1000-b300.yaml).
Check a file with `workersim --config <file> validate`.

Extra per-group fields beyond the flags above:

| Field | Meaning |
|---|---|
| `nvlink_domain_workers` | Workers per multi-node NVLink domain (NVIDIA, e.g. `18` for NVL72 with 4 cards). Reported as the `nvidia.com/gpu.clique` topology. |
| `kv_transfer_ifname` | Reported as the Worker's KV-transfer network interface. |
| `reserved_ram_gib`, `reserved_vram_gib` | System reservation per Worker / per card (defaults 2 and 1 GiB). |

Network-level fields: `network.npu_roce_cidr` (default `10.200.0.0/16`) gives each Ascend
NPU a RoCE address, which MindIE multi-node placement needs; `null` disables it.
`network.worker_ip_cidr` (`--worker-ip-cidr`) gives each Worker its own IP. When started
as root with `CAP_NET_ADMIN`, WorkerSim adds missing addresses itself. Otherwise prepare
the host once with [`configure_virtual_network.py`](scripts/configure_virtual_network.py).

A renamed or resized card keeps its preset's vendor. For NVIDIA cards, override the
architecture with `gpu_compute_capability` and `gpu_arch_family`. For any vendor, override
driver and runtime versions with `gpu_driver_version` and `gpu_runtime_version`.

### Ports and large fleets

| Service | Default |
|---|---|
| Worker API | `20100` + Worker index |
| Worker metrics | `21100` + Worker index |
| Model endpoints | 20 ports per Worker from `40000` (1000 Workers: 40000–59999) |
| Fleet control | `127.0.0.1:20099` |

With `network.worker_ip_cidr`, model ports have no per-Worker offset. Native Workers also
share the base API and metrics ports, each on its own IP.
Model ports are opened only when a model runs. Complex PD/distributed layouts may need
more than 20 ports per Worker: raise `network.instance_port_end` in YAML.

For several hundred Workers, run with `--privileged` (or reserve ports yourself with
[`configure_port_reservations.py`](scripts/configure_port_reservations.py)), keep the
container's open-file limit at 65536 or more, and size the GPUStack Server and database
for the load: every simulated Worker talks to the Server as a real one does. Workers
start at 5 per second by default (`simulation.registration_rate`).

### How WorkerSim matches a real Worker

WorkerSim reproduces GPUStack 2.3.1's Worker traffic: six event watches per Worker,
heartbeat and status every 30 s, watch caches and reconnects, orphan-workload sweeps,
restart of failed instances with backoff (10 s doubling to 300 s), and runtime-metrics
collection normalized with the Server's metrics config. Details:
[communication contract](docs/native-worker-communication.md). A Server version mismatch
only logs a warning, as on a real Worker.

### Validation reports

| Scenario | Report |
|---|---|
| 1000-Worker protocol fixture; real-Server 500/1000 limits | [Scale validation](docs/scale-1000-validation.md) |
| 100 Workers / 800 B300 devices on unmodified GPUStack | [Integration](docs/workersim-040-validation.md) |
| Native: per-Worker IPs, `--group`, CI smoke; 200 Workers / 1,600 GPUs | [Native validation](docs/native-validation-2026-12-17.md) |
| Native: PD 5P3D scheduling time at 200 Workers, stock and experimental fixes | [PD scheduling example](examples/pd-scheduling/) |
| GLM-5.3 PD 5P3D at 10–100 Workers | [PD experiment](docs/glm53-pd-benchmark-2026-11-17.md) |
| Enterprise build: 50 B300 Workers, 116 running replicas | [Deployment](docs/demo2-deployment-2026-11-17.md) |
| Ascend: 3 Workers, 24 × 910B4 | [910B4 acceptance](docs/demo2-910b4-2026-11-17.md) |
| Upgrade with custom CUDA/CANN devices | [Upgrade](docs/demo2-upgrade-2026-11-20.md) |

### Limitations

- Only NVIDIA and Ascend devices are simulated.
- Benchmarks and cache services are not executed; tunnel proxy mode, `/cluster-proxy` and
  GGUF parsing are not simulated.
- Embeddings are fixed vectors, rerank keeps input order, speech is 0.25 s of silence.
- Model metrics appear about 30 s after a model starts running, as on a real Worker.
- Not every backend/layout combination has been validated against a real Server.

### Development

Requires Python 3.11+.

```bash
pip install -e '.[dev]'
ruff check workersim scripts tests
pytest -q
workersim --server-url http://<server> --workers 2 --dry-run
```

Releases: [publishing guide](docs/publishing.md).

## License

See [LICENSE](LICENSE). Derived GPUStack code keeps its
[original license](workersim/_vendor/LICENSE-GPUStack.txt) and
[attribution](workersim/_vendor/NOTICE.md).
