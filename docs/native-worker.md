# GPUStack v2.3.1 native Workers · 原生 Worker

Start with the [two-Worker example](../README.md#native-workers-for-scheduling-tests-recommended).
For a scheduling test, use the `gpustack/workersim:0.1.6-native` image, built from
[Dockerfile.native](../Dockerfile.native). The build and launcher check the GPUStack
release, commit and [selected source hashes](../workersim/data/native_worker_sources.json).
`gpustack/workersim:0.1.6` without the `-native` suffix runs the separate protocol simulator.

先按[双 Worker 示例](../README.zh-CN.md#用原生-worker-复测调度推荐)启动。
复测调度时请用 `gpustack/workersim:0.1.6-native` 镜像，它由 `Dockerfile.native` 构建。构建和启动时会校验
GPUStack 版本、提交和关键源码哈希。不带 `-native` 后缀的 `gpustack/workersim:0.1.6` 运行协议模拟器。

## Network and identity · 网络与身份

Use a dedicated test cluster. The example uses Linux host networking, so the listeners
are directly reachable on the host. Restrict access to the Server, gateway and monitoring
clients. Set `--server-url` to the root URL without `/v2`. Set `--worker-ip` to a local,
private IPv4 address reachable **from the Server**. For a bridged Server container on the
same host, its bridge gateway is often suitable. The container's loopback points to itself.

使用独立测试集群。示例采用 Linux 主机网络，监听端口直接位于主机上，请仅允许 Server、
网关和监控端访问。`--server-url` 填写不含 `/v2` 的根地址。`--worker-ip` 必须是本机已有、
**Server 可达**的内网 IPv4 地址。若 Server 容器在同机使用桥接网络，通常可选它的网桥网关。
该容器的回环地址只指向它自身。

| Listener / 监听 | Flag / 参数 | Shared IP / 共享 IP | `--worker-ip-cidr` |
|---|---|---|---|
| Local status / 本机状态 | `--control-port` | `127.0.0.1:20099` | `127.0.0.1:20099` |
| Worker API | `--worker-port` | `20100` + slot | `20100` on every IP / 各 IP 相同 |
| Metrics / 指标 | `--worker-metrics-port` | `21100` + slot | `21100` on every IP / 各 IP 相同 |
| Model endpoints / 模型服务 | `--model-port-start` | `40000` + 20 × slot | `40000–40019` on every IP / 各 IP 相同 |

Slots start at zero. Setting `--worker-port` also sets the status port to one less unless
overridden. Worker API, metrics and model endpoints bind to the Worker IP.
`--advertise-address` changes the reported address only. With `--worker-ip-cidr`, each
Worker reports and binds its own alias, and GPUStack detects `workersim0` as its interface.
GPUStack checks a free model port by binding `0.0.0.0`, which in one shared namespace would
also see the other Workers' engines; each Worker checks its own IP and loopback instead,
as a separate machine would. Native mode ignores YAML `network.bind_host`. Started as root with `--privileged`, the
container reserves the fleet's listener ports on the host, as protocol mode does
(`--no-reserve-ports` skips this). Otherwise, check for collisions with other listeners
and the ephemeral port range before scaling.

序号从 0 开始。指定 `--worker-port` 后，状态端口默认为该值减 1，仍可单独覆盖。
Worker API、指标和模型端口绑定到 Worker IP。`--advertise-address` 只修改上报地址。
使用 `--worker-ip-cidr` 时，每个 Worker 绑定并上报各自的地址，GPUStack 检测到的网卡为 `workersim0`。
GPUStack 通过绑定 `0.0.0.0` 检查模型端口是否空闲；所有 Worker 共用一个网络命名空间时，
这会把其他 Worker 的引擎也算进去。因此每个 Worker 只检查自己的 IP 和回环地址，与独立机器一致。
原生模式忽略 YAML 的 `network.bind_host`。以 root 加 `--privileged` 启动时，容器与协议模式一样
在主机上预留监听端口（`--no-reserve-ports` 可跳过）。否则请在扩容前检查现有监听和临时端口范围。

### Privileges · 权限

| Run as / 运行方式 | Host setup / 主机配置 | Use for / 适用 |
|---|---|---|
| `--user 10001:10001 --cap-drop ALL` | None. Aliases must already exist. / 无，地址须已存在 | Shared IP, hardened / 共享 IP，加固 |
| Default (root, Docker's default capabilities) / 默认 | Port reservation is attempted and skipped. / 尝试预留端口但会跳过 | Shared IP / 共享 IP |
| `--cap-add NET_ADMIN` | Adds Worker IP aliases. / 添加 Worker IP | Per-Worker IP / 独立 IP |
| `--privileged` | Adds aliases and reserves ports. / 添加 IP 并预留端口 | Per-Worker IP, large fleets / 独立 IP，大规模 |

In all cases the Workers run as UID 10001. A root start changes only WorkerSim's own
dummy interface and state directory, then switches user before any Worker starts. It
refuses to modify an interface that WorkerSim did not create. With `--cap-drop ALL`, also
pass `--user 10001:10001`, because root cannot switch users without capabilities. For
an unprivileged container with per-Worker IPs, prepare the host once with
`sudo python3 scripts/configure_virtual_network.py --cidr 10.250.0.0/22 --count 1000 --persist`.

所有方式下 Worker 均以 UID 10001 运行。以 root 启动时只改动 WorkerSim 自己的 dummy 网卡和状态目录，
在启动任何 Worker 之前切换用户，并拒绝修改非 WorkerSim 创建的网卡。使用 `--cap-drop ALL` 时须同时加
`--user 10001:10001`，因为不具备相应权限的 root 无法切换用户。若要以非特权容器运行独立 IP 模式，
先在主机上执行一次
`sudo python3 scripts/configure_virtual_network.py --cidr 10.250.0.0/22 --count 1000 --persist`。

Pass a cluster registration token with `-e GPUSTACK_REGISTRATION_TOKEN`. If present,
`GPUSTACK_TOKEN` takes precedence. For labels and the Server-side readiness check, also
pass an admin API key with `-e GPUSTACK_API_KEY`. The supervisor removes it from the
environment of the Worker processes. Keep credentials out of YAML and shell arguments.
Use one private state volume per fleet. A root start makes it writable by `10001:10001`. Keep the same name
prefix and volume across restarts. CLI `--data-dir /data` stores state under
`/data/workersim/native/<namespace>/<worker>`.

用 `-e GPUSTACK_REGISTRATION_TOKEN` 传入集群注册令牌。若同时传入 `GPUSTACK_TOKEN`，
后者优先。设置标签和在 Server 侧检查就绪状态时，还需用 `-e GPUSTACK_API_KEY` 传入管理员 API Key。
父进程会将该变量从 Worker 子进程的环境中移除。请勿将令牌写入 YAML 或命令行参数。
每组进程使用独立的数据卷。以 root 启动时会将数据卷交给 `10001:10001`。重启时沿用名称前缀和数据卷。
命令行指定 `--data-dir /data` 时，各 Worker 的身份和凭据存放在 `/data/workersim/native/<namespace>/<worker>`。

## Plan a mixed fleet · 规划混合集群

This preview needs no token and starts no Workers. It resolves to 200 Workers and 1,600
GPUs on `10.250.0.1–10.250.0.200`, each using model ports `23000–23019`. H200 and L40 use
renamed profiles and retain the original architectures and drivers.

以下预览无需令牌，也不会启动 Worker。预期为 200 个 Worker、1,600 张卡，地址为
`10.250.0.1–10.250.0.200`，每个 Worker 的模型端口均为 `23000–23019`。H200 和 L40
使用相近预设改名，架构和驱动沿用预设值。

```bash
docker run --rm --network none gpustack/workersim:0.1.6-native \
  --server-url "$SERVER_URL" --worker-ip-cidr 10.250.0.0/22 --data-dir /data \
  --model-port-start 23000 --model-rps 0 --label simulated=true \
  --group b300-288gb:50x8,prefix=b300,label.pool=b300 \
  --group "h20-141gb:50x8,prefix=h200,gpu-name=NVIDIA H200,label.pool=h200" \
  --group "l40s-48gb:20x8,prefix=l40,gpu-name=NVIDIA L40,label.pool=l40" \
  --group h100-80gb:20x8,prefix=h100,label.pool=h100 \
  --group rtx-pro-6000-96gb:10x8,prefix=rtx6000,label.pool=rtx6000 \
  --group b200-180gb:50x8,prefix=b200,label.pool=b200 --dry-run
```

Shorthand `PROFILE:WORKERSxGPUS` sets the profile, Worker count and GPUs per Worker.
`gpu-name`, `gpu-memory-gib`, `compute-capability`, `arch-family`, `driver-version` and
`runtime-version` adjust the card. `label.KEY=VALUE` and `--label` add labels.
To run a smaller subset, use the desired groups in the README command and omit
`--dry-run`. Native Workers register only GPUStack's built-in labels. When
`GPUSTACK_API_KEY` is set, the supervisor applies global and group labels through
`POST /v2/workers/labels` after each Worker registers. The Server merges them into the
Worker record, so they survive Worker restarts. A Worker that registers under a new ID
gets them again. A Worker counts as ready only after this has succeeded.

简写 `预设:台数x卡数` 指定预设、Worker 数量和每台卡数。`gpu-name`、`gpu-memory-gib`、
`compute-capability`、`arch-family`、`driver-version` 和 `runtime-version` 用于调整卡的属性。
`label.键=值` 和 `--label` 用于添加标签。小规模试跑时，在 README 的启动命令中改用所需的分组，
并去掉 `--dry-run`。原生 Worker 只注册 GPUStack 内置标签。设置 `GPUSTACK_API_KEY` 后，
每个 Worker 注册完成时，父进程通过 `POST /v2/workers/labels` 设置全局和分组标签。
Server 将标签合并到 Worker 记录中，Worker 重启后仍保留；以新 ID 注册的 Worker 会重新设置。
标签设置成功后，该 Worker 才计为就绪。

The same fleet in YAML · 对应的 YAML：

```yaml
server:
  url: http://10.0.0.5
network:
  worker_ip_cidr: 10.250.0.0/22
  instance_port_start: 23000
simulation:
  data_dir: /data
worker_groups:
  - {name_prefix: b300, count: 50, gpu_profile: b300-288gb, labels: {pool: b300}}
  - name_prefix: h200
    count: 50
    gpu_profile: h20-141gb
    gpu_name: NVIDIA H200
    labels: {pool: h200}
  - name_prefix: rtx5090
    count: 4
    gpu_profile: rtx4090-24gb
    gpu_count: 2
    gpu_name: NVIDIA GeForce RTX 5090
    gpu_memory_gib: 32
    gpu_compute_capability: "12.0"
    gpu_arch_family: Blackwell
    labels: {pool: rtx5090}
```

For YAML, add `-v "$PWD/fleet.yaml:/config/fleet.yaml:ro"` before the image name
and omit all arguments after it. Set `server.url`, `network.worker_ip` and
`network.advertise_address` explicitly. Set `simulation.data_dir` to `/data` for
the mounted volume. To preview, append `--config /config/fleet.yaml validate`.

若使用 YAML，请在镜像名前加 `-v "$PWD/fleet.yaml:/config/fleet.yaml:ro"`，去掉镜像名后的参数。
在文件中填写 `server.url`、`network.worker_ip` 和 `network.advertise_address`，
并将 `simulation.data_dir` 设为数据卷路径 `/data`。预览时在镜像名后加
`--config /config/fleet.yaml validate`。

## Readiness and timing · 就绪检查与计时

The supervisor serves only `GET /status` on loopback. Use protocol mode for `/scale`
and `/fault`. The process list grows during startup. An unexpected child exit stops the fleet.
In scripts and CI, block until the fleet is usable:

父进程仅在回环地址提供 `GET /status`。需要 `/scale` 或 `/fault` 时使用协议模式。
启动期间进程列表会逐步增加，任一子进程意外退出会使整组停止。脚本和 CI 中可等待集群就绪：

```bash
docker exec workersim-native python -m workersim.native wait --timeout 900
docker exec workersim-native python -m workersim.native status
```

`wait` prints what is still missing whenever that changes. It exits 0 when every Worker
has started, is online and registered, has six watches connected and has its labels
applied. With `GPUSTACK_API_KEY` in the container environment, every Worker must also be
**Ready** on the Server. It exits non-zero on timeout or if the fleet stops.

`wait` 在尚未满足的条件变化时打印出来。全部 Worker 已启动、在线、已注册、六路订阅均已连通且标签
已设置后返回 0。容器环境中有 `GPUSTACK_API_KEY` 时，还要求 Server 上每个 Worker 均为 **Ready**。
超时或整组停止时返回非 0。

| Field / 字段 | Meaning / 含义 |
|---|---|
| `target`, `workers` | Configured count and current children / 目标数量与当前子进程列表 |
| `online` | Parent received a report within 15 s / 父进程在 15 秒内收过子进程报告 |
| `registered` | Worker has a Server ID / Worker 已取得 Server 分配的 ID |
| `watch_states` | Six native client watch flags / 原生客户端的六路订阅标记 |
| `assignments[].phase` | Local synthetic engine phase / 本地模拟引擎阶段 |

Before timing, match Worker IDs against **Ready** Workers on the Server, check GPU counts,
all six watch flags and the background allocations. From the Server network, probe
`/healthz` on a Worker API port and `/metrics` on its metrics port. Record the time from
submission to the last required assignment separately from time to **Running** with
usable ports. Neither local engine state nor synthetic request latency measures scheduling.

计时前对照 Server 上 **Ready** 的 Worker ID、卡数、六路订阅和背景负载占卡量。
从 Server 网络访问 Worker API 的 `/healthz` 及指标端口的 `/metrics`。分别记录提交到
最后一个所需实例分配完成的时间，以及到全部 **Running** 且端口可用的时间。
本地引擎阶段和模拟请求延迟都不能直接代表调度耗时。

## Capacity and limits · 资源与边界

Each process runs GPUStack's client, threads, watches and reporting loops. At 200 Workers,
expect 1,200 watch streams. Increase counts in stages and monitor CPU, memory, PID and
file limits, Server request latency and database pool waits. The YAML settings
`simulation.registration_rate` (5/s) and `simulation.registration_concurrency` (8) throttle startup.
The native Worker controls heartbeat and status timing. Protocol-mode scale results
do not predict native capacity.

每个进程各自运行 GPUStack 客户端、线程、订阅和上报任务。200 个 Worker 预计有 1,200 路订阅。
请逐步扩容，观察 CPU、内存、进程与线程数、文件描述符、Server 请求延迟和数据库连接池等待。
YAML 的 `simulation.registration_rate`（默认每秒 5 个）和 `simulation.registration_concurrency`
（默认 8）只控制启动。心跳和状态周期由原生 Worker 决定。协议模式的规模数据不能直接用于原生模式。

Use single-Worker replicas. PD roles may run on different Workers within the same local
fleet. A single replica spanning multiple Workers is unsupported. The Worker simulates
the local fixture `/models/workersim-llama` or a full Hugging Face repository. The Server
may still need model metadata. No weights, real inference or KV transfer are exercised.

The launcher calls `Worker.start_async()` after creating a GPUStack Config. It skips
CLI bootstrap of Kubernetes, external tools and chat templates. Simulated downloads
use threads. Simulated engines replace the backend child process, so extra requests
and configuration snapshots from that process are absent. The native managers still
watch benchmark and cache service assignments, but this image rejects their runtime
launches. Keep the unauthenticated simulated engine ports on a trusted test network.

每个副本须放在单个 Worker 上。同一组本机进程内，PD 的各角色可以放在不同 Worker 上。
暂不支持一个副本跨多个 Worker。Worker 支持内置本地模型 `/models/workersim-llama`
和完整 Hugging Face 仓库的模拟下载。Server 仍可能需要访问模型元数据。
此模式不加载实际权重，也不验证真实推理或 KV 传输性能。

启动器创建 GPUStack Config 后直接调用 `Worker.start_async()`，跳过 Kubernetes、
外部工具和对话模板的初始化。模拟下载使用线程。模拟引擎替代后端子进程，因此缺少
该子进程发出的额外请求和配置快照。原生管理器保留对 benchmark 和 cache service
的事件订阅，镜像会拒绝启动这两类运行时。模拟引擎端口没有鉴权，只允许可信测试网络访问。
