# GPUStack WorkerSim

[![CI](https://github.com/pengjiang80/gpustack-workersim/actions/workflows/ci.yml/badge.svg)](https://github.com/pengjiang80/gpustack-workersim/actions/workflows/ci.yml)
[![Docker Hub](https://img.shields.io/badge/Docker%20Hub-gpustack%2Fworkersim-2496ED?logo=docker)](https://hub.docker.com/r/gpustack/workersim)

**在一台 CPU 机器上，为真实 GPUStack 集群添加成百上千个模拟 GPU Worker。**

WorkerSim 向未修改的 GPUStack Server 注册虚拟 Worker。Server 负责实际调度，WorkerSim
模拟硬件、模型下载和推理。

[English](README.md) · [Releases](https://github.com/pengjiang80/gpustack-workersim/releases)

## GPUStack dev 协议模拟镜像

`dev` 标签适配 GPUStack `63be4bf`（`v0.0.0`），支持 PD 执行计划 schema 1。
在 Linux AMD64 主机上拉取镜像并检查配置。

```bash
docker pull gpustack/workersim:dev
docker run --rm --network none gpustack/workersim:dev \
  --server-url http://localhost:8080 --worker-ip 127.0.0.1 \
  --workers 20 --profile h20-141gb --dry-run
```

本地构建可运行 `docker build --build-arg WORKERSIM_GPUSTACK_DEV=1 -t gpustack/workersim:dev .`。
维护者在 **Publish Docker image** 工作流中勾选 `dev_only`，留空 `source_tag` 并保持
`update_latest` 未勾选，即可只发布此标签。

启动参数沿用下文的协议模式。升级已有集群时，复用原来的 Server URL、Worker 名称前缀、
命名空间和数据卷，同一组 Worker 同时只能由一个容器管理。模拟器按实例读取服务端保存的
角色配置和端口声明，支持 vLLM 和 SGLang 托管的 P/D 模拟（含 NIXL），暂不支持 E/P/D、
自定义 Router 和 Motor。默认构建仍适配 GPUStack v2.3.1。

dev 镜像会用注册时的 Worker UUID 和服务端确认的归属上报主机、磁盘和 GPU 指标，
供集群、Worker 和模型部署的资源图表使用。归属无法确认时，模拟器会停止上报这组指标。
引擎指标来自模拟负载。网关入口延迟需要实际经过网关的请求，首 Token 延迟还需要流式请求。

## 用原生 Worker 复测调度（推荐）

复现 GPUStack **v2.3.1** 的调度延迟或测试预填充与解码分离（PD）时，建议使用原生模式。
每个 Worker 独立运行一个进程，沿用该版本的注册、心跳、事件订阅和上报代码。GPU、模型下载和推理引擎
均为模拟。一个容器即可在装有 Docker 的 Linux amd64 内网主机上运行整组 Worker。请使用独立的测试集群。

**1. 拉取镜像。** 原生模式使用单独的标签 `0.1.6-native`。

```bash
docker pull gpustack/workersim:0.1.6-native
```

如需从源码构建，在仓库根目录执行 `docker build -f Dockerfile.native -t gpustack/workersim:0.1.6-native .`。

**2. 日常测试：两个 Worker 共享一个 IP。** 将 `SERVER_URL` 设为 Server 根地址，`WORKER_IP`
设为本机上 Server 可访问的内网 IPv4 地址，并把该集群的注册令牌导出为环境变量
`GPUSTACK_REGISTRATION_TOKEN`。容器以非特权 UID 10001 运行。

```bash
docker run -d --name workersim-native --init --network host --user 10001:10001 \
  --cap-drop ALL --security-opt no-new-privileges --ulimit nofile=65536:65536 \
  -e GPUSTACK_REGISTRATION_TOKEN -v workersim-native-data:/data \
  gpustack/workersim:0.1.6-native --server-url "$SERVER_URL" --worker-ip "$WORKER_IP" \
  --worker-name lab-h100 --workers 2 --profile h100-80gb --gpus-per-worker 8 \
  --data-dir /data --model-port-start 23000
docker exec workersim-native python -m workersim.native wait --timeout 600
```

所有 Worker 注册完成且订阅全部连通后，`wait` 返回 0。设置管理员 API Key `GPUSTACK_API_KEY` 后，
`wait` 还要求 Server 上每个 Worker 均为 **Ready**。

**3. 调度压测：混合卡型，每个 Worker 一个 IP。** 分布在不同主机上的真实 Worker 使用相同端口。
`--worker-ip-cidr` 从内网网段为每个 Worker 分配独立地址（最多 1000 个 Worker），因此各 Worker
上报的端口也相同，例如 `10.250.0.1:20100` 和 `10.250.0.2:20100`。还需导出管理员 API Key
`GPUSTACK_API_KEY`：真实 Worker 只注册内置标签，分组标签由容器通过 Server API 设置。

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

- 每个 `--group 预设:台数x卡数,键=值,...` 对应一种硬件。`gpu-name`、`gpu-memory-gib`、
  `compute-capability`、`arch-family`、`driver-version` 和 `runtime-version` 用于调整卡的属性，
  `label.键=值` 添加 Worker 标签，可用于 `worker_selector`。
  `docker run --rm gpustack/workersim:0.1.6-native --list-profiles` 列出全部预设。如需在没有令牌时预览，
  用 `docker run --rm --network none` 运行相同参数并加上 `--dry-run`。
- 每个 Worker 约占 60 MiB 内存（200 个 Worker 实测 12.1 GiB）。
- 容器启动时先以 root 在 WorkerSim 专用的 dummy 网卡 `workersim0` 上补齐缺少的 `/32` 地址，
  并预留监听端口，然后切换到 UID 10001，再启动各 Worker。用 `--cap-add NET_ADMIN` 代替
  `--privileged` 时可以添加地址，但无法预留端口。
- 同机的 Server（包括桥接网络中的容器）可直接访问这些地址。其他主机上的 Server 需添加路由：
  `ip route add 10.250.0.0/22 via <WorkerSim 主机 IP>`。云网络可能还需配置 VPC 路由或关闭
  源/目的地址检查。
- 地址在主机重启后失效，容器启动时会重新添加。

**4. 查看状态与清理。**

```bash
docker exec workersim-native python -m workersim.native status           # 各 Worker 明细
docker rm -fv workersim-native
docker run --rm --network host --cap-add NET_ADMIN gpustack/workersim:0.1.6-native network-down
docker volume rm workersim-native-data                                     # 需要全新环境时
```

`network-down` 删除各 Worker 的 IP，仅在第 3 步之后需要。网络隔离、端口范围、YAML 配置、
资源规划和 PD 支持范围见[原生 Worker 指南](docs/native-worker.md)。

**5. CI 与示例。** [`scripts/native_smoke.py`](scripts/native_smoke.py) 即 CI
（[native.yml](.github/workflows/native.yml)）运行的端到端检查。在任意装有 Docker 的 Linux 主机上克隆本仓库即可运行。
它会启动临时 Server 和混合集群，等待就绪，检查卡、标签和 IP，然后部署模型、调用网关，最后全部清理。

```bash
python3 scripts/native_smoke.py --image gpustack/workersim:0.1.6-native
python3 scripts/native_smoke.py --image gpustack/workersim:0.1.6-native --worker-ip-cidr 10.250.0.0/24
```

[`examples/pd-scheduling`](examples/pd-scheduling/) 在一台主机上完成 200 个 Worker、带背景负载的
5 预填充 / 3 解码 PD 部署计时。

## 快速开始

下文介绍 **协议模式**（`gpustack/workersim:0.1.6`）。它在一个进程中模拟 Worker 通信，
兼容原有的 CLI、Compose 配置以及 `/scale`、`/fault` 控制接口。

需要 GPUStack **2.3.1** Server，以及一台装有 Docker 的 Linux amd64 主机。

**1.** 在 GPUStack 中打开 **集群 → 添加 Worker**，复制命令，形如：

```bash
sudo docker run -d --name gpustack-worker \
  -e "GPUSTACK_RUNTIME_DEPLOY_MIRRORED_NAME=gpustack-worker" \
  -e "GPUSTACK_TOKEN=<集群Token>" \
  --restart=unless-stopped --privileged --network=host \
  --volume /var/run/docker.sock:/var/run/docker.sock \
  --volume gpustack-data:/var/lib/gpustack \
  --runtime nvidia \
  gpustack/gpustack:v2.3.1 \
  --server-url http://<server> --worker-ip <主机IP>
```

**2.** 修改三处：

- 镜像换成 `gpustack/workersim:0.1.6`；
- 删除 `--runtime nvidia`（如有 `--device /dev/infiniband` 也删除）；
- 在末尾加上 Worker 数量和硬件。

```bash
sudo docker run -d --name workersim \
  -e "GPUSTACK_TOKEN=<集群Token>" \
  --restart=unless-stopped --privileged --network=host \
  --volume gpustack-data:/var/lib/gpustack \
  gpustack/workersim:0.1.6 \
  --server-url http://<server> --worker-ip <主机IP> \
  --workers 20 --profile h100-80gb
```

**3.** 在 UI 中查看集群：20 个名为 `<主机名>-sim-001` … `-020` 的 Worker 变为 **Ready**，
每个有 8 张 H100。之后照常部署模型。

```bash
docker logs -f workersim                    # 启动日志和错误
curl -s http://127.0.0.1:20099/status       # Fleet 状态
```

## 选择 Worker 数量和硬件

| 参数 | 默认值 | 含义 |
|---|---|---|
| `--workers N` | `1` | Worker 数量（每个容器最多 1000）。 |
| `--profile 名称` | `h100-80gb` | 硬件预设，见下表。 |
| `--gpus-per-worker N` | 预设值 | 每个 Worker 的卡数。 |
| `--gpu-name 文本` | 预设值 | GPUStack 中显示的设备名。 |
| `--gpu-memory-gib N` | 预设值 | 单卡显存。 |
| `--cpu-cores N` · `--memory-gib N` · `--disk-gib N` | 预设值 | 主机 CPU 线程、内存、磁盘。 |
| `--label KEY=VALUE` | — | Worker 标签，可重复。 |
| `--worker-name 前缀` | `<主机名>-sim` | 名称前缀：`前缀-001`、`前缀-002` … |
| `--model-rps N` | `2` | 每个运行中模型的模拟后台请求速率（`0` 为空闲）。 |
| `--dry-run` | — | 只显示将要启动的内容，然后退出。 |

| 预设 | 设备 | 单卡显存 | 代际 · 计算能力 | 卡数 | CPU | 内存 | 磁盘 |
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

可用 `--list-profiles` 从镜像中列出。各预设的区别在于单卡显存和代际，也就是 Scheduler 实际
比较的属性；调度上完全等价的卡不重复提供，可用 `--gpu-name` 改名（例如把 H200 显示为
H20 141 GiB）。`ascend-a3-64gb` 为一卡双芯，与 `npu-smi` 一样上报为 8 张卡共 16 个设备。

**混合集群：** 用多个 `--group` 代替 `--workers`/`--profile`。分组可以 `预设[:台数[x卡数]]` 开头，
未指定台数时默认为 1。

```bash
  --group b300-288gb:10x4,label.pool=b300 \
  --group workers=3,profile=ascend-910b4-64gb
```

分组键：`workers`、`profile`、`gpus`、`prefix`、`gpu-name`、`gpu-memory-gib`、
`compute-capability`、`arch-family`、`driver-version`、`runtime-version`、`cpu-cores`、
`memory-gib`、`disk-gib`、`nvlink-domain-workers`、`kv-transfer-ifname` 以及 `label.键=值`。
分组标签与全局 `--label` 同名时，以分组标签为准。

**环境变量：** Worker 数量和硬件参数也可写成 `-e WORKERSIM_<参数>`，例如
`-e WORKERSIM_WORKERS=20 -e WORKERSIM_PROFILE=b300-288gb`。分组：
`-e WORKERSIM_GROUPS="workers=10,profile=b300-288gb;workers=3,profile=ascend-910b4-64gb"`。

## 模拟内容

- **Worker：** 注册、心跳、状态、标签和持久化身份。
- **硬件：** GPU/NPU 的使用率、显存、温度和功耗随部署的模型变化。
- **部署：** 真实调度结果经过 initializing → starting → running；支持副本、跨 Worker 和
  PD（prefill/decode/router）布局。
- **模型文件：** 下载进度和 Ready 状态，不实际下载。
- **接口：** 聊天（含流式）、embedding、rerank、转写和语音通过 GPUStack 网关返回固定的模拟结果。
- **指标：** GPUStack 原生格式的 Worker 与模型指标，可接入 Prometheus/Grafana。
- **Server 压力：** 模拟 2.3.1 Worker 的请求、watch 和上报周期。

不进行任何计算：没有推理、GPU kernel 或权重下载。吞吐、延迟和使用率均为模拟值，不是性能测试结果。

---

## 进阶用法

### docker 命令说明

- `--privileged` 可选。加上后，WorkerSim 每次启动会在主机上预留端口（约 50 个 Worker 以上建议使用），
  随后以非特权用户运行。
- 必须使用 `--network=host`：GPUStack 和 Prometheus 需要连接 Worker 端口。
- `GPUSTACK_TOKEN`、`--server-url`、`--worker-ip`、`--advertise-address`、`--worker-port`、
  `--worker-metrics-port` 与真实 Worker 含义相同。其他 GPUStack 参数会被忽略，不使用 Docker socket。
- Worker 身份保存在 `gpustack-data` volume 的 `workersim/` 目录。保留 volume，重启后仍是同一批 Worker。
- 同一主机运行第二个 WorkerSim 容器时，使用独立 volume 和不重叠的端口，例如
  `--worker-port 20600 --worker-metrics-port 20700 --model-port-start 44000`
  （控制端口默认为 20599，可用 `--control-port` 指定）。

### 故障与扩缩容测试

Fleet 控制接口监听在主机的 `127.0.0.1:20099`。

```bash
# 让部分 Worker 离线：只保留前 5 个在线
curl -X POST http://127.0.0.1:20099/scale -H 'Content-Type: application/json' -d '{"count": 5}'

# 让某个模型实例失败（与真实 Worker 一样按退避策略重启）
curl -X POST http://127.0.0.1:20099/fault -H 'Content-Type: application/json' \
  -d '{"worker": "<worker名>", "instance_id": 10, "action": "fail-instance"}'
```

离线状态在 GPUStack 心跳宽限期之后显示。

### YAML 配置与 Compose

需要可重复的配置时，用文件描述 Fleet。参数可与 `--config` 组合，参数优先。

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

使用 Compose 启动：编辑 [`configs/docker.yaml`](configs/docker.yaml)，然后

```bash
export GPUSTACK_REGISTRATION_TOKEN='<集群Token>'
docker compose up -d --no-build
```

更多示例：[GPU/NPU 混合](configs/custom-gpu.yaml)、[50 个 Worker](configs/fleet-50.yaml)、
[100 个 B300 Worker](configs/fleet-100-b300.yaml)、[1000 个 B300 Worker](configs/fleet-1000-b300.yaml)。
可用 `workersim --config <文件> validate` 检查。

参数之外的分组字段：

| 字段 | 含义 |
|---|---|
| `nvlink_domain_workers` | 每个多节点 NVLink 域的 Worker 数（NVIDIA，例如 4 卡 NVL72 为 `18`），以 `nvidia.com/gpu.clique` 拓扑上报。 |
| `kv_transfer_ifname` | 上报为 Worker 的 KV 传输网卡。 |
| `reserved_ram_gib`、`reserved_vram_gib` | 每个 Worker / 每张卡的系统预留（默认 2 和 1 GiB）。 |

网络字段：`network.npu_roce_cidr`（默认 `10.200.0.0/16`）为每张 Ascend NPU 分配 RoCE 地址，
MindIE 多节点放置需要；设为 `null` 关闭。`network.worker_ip_cidr`（`--worker-ip-cidr`）为每个 Worker 分配独立 IP。以 root 身份启动且具备
`CAP_NET_ADMIN` 时，WorkerSim 会自动补齐地址；否则请先用
[`configure_virtual_network.py`](scripts/configure_virtual_network.py) 在主机上配置一次。

改名或修改显存的卡仍保留预设的厂商。NVIDIA 卡可用 `gpu_compute_capability` 和 `gpu_arch_family`
覆盖架构，各厂商均可用 `gpu_driver_version` 和 `gpu_runtime_version` 覆盖驱动和运行时版本。

### 端口与大规模部署

| 服务 | 默认值 |
|---|---|
| Worker API | `20100` + Worker 序号 |
| Worker metrics | `21100` + Worker 序号 |
| 模型端口 | 每个 Worker 20 个，从 `40000` 起（1000 个 Worker：40000–59999） |
| Fleet 控制 | `127.0.0.1:20099` |

设置 `network.worker_ip_cidr` 后，模型端口不再按 Worker 序号偏移。原生 Worker 的 API 和指标端口
也相同，各自绑定自己的 IP。
模型端口只在模型运行时打开。复杂的 PD/分布式布局可能需要每个 Worker 多于 20 个端口，
可在 YAML 中调大 `network.instance_port_end`。

数百个 Worker 时，请使用 `--privileged`（或用
[`configure_port_reservations.py`](scripts/configure_port_reservations.py) 自行预留端口），
保持容器打开文件数上限不低于 65536，并按负载配置 GPUStack Server 和数据库：每个模拟 Worker
都像真实 Worker 一样访问 Server。默认每秒启动 5 个 Worker（`simulation.registration_rate`）。

### 与真实 Worker 的一致性

WorkerSim 复现 GPUStack 2.3.1 Worker 的通信：每个 Worker 6 路事件 watch、每 30 秒心跳和状态、
watch 缓存与重连、孤儿负载清理、失败实例按退避（10 秒起翻倍，最长 300 秒）重启，以及按 Server
指标配置归一化的 runtime metrics。详见[通信约定](docs/native-worker-communication.md)。
Server 版本不一致时与真实 Worker 一样只记录警告。

### 验证报告

| 场景 | 报告 |
|---|---|
| 1000 Worker 协议测试；真实 Server 500/1000 限制 | [规模验证](docs/scale-1000-validation.md) |
| 原版 GPUStack 上 100 Worker / 800 张 B300 | [集成验证](docs/workersim-040-validation.md) |
| 原生 Worker：独立 IP、`--group`、CI 冒烟；200 Worker / 1,600 卡 | [原生验证](docs/native-validation-2026-12-17.md) |
| 原生 Worker：200 Worker 下 PD 5P3D 调度耗时，原版与实验修复对比 | [PD 调度示例](examples/pd-scheduling/) |
| GLM-5.3 PD 5P3D，10–100 Worker | [PD 实验](docs/glm53-pd-benchmark-2026-11-17.md) |
| 企业版：50 个 B300 Worker，116 个运行副本 | [部署验收](docs/demo2-deployment-2026-11-17.md) |
| Ascend：3 个 Worker，24 张 910B4 | [910B4 验收](docs/demo2-910b4-2026-11-17.md) |
| 自定义 CUDA/CANN 设备的升级 | [升级验证](docs/demo2-upgrade-2026-11-20.md) |

### 限制

- 仅模拟 NVIDIA 和 Ascend 设备。
- 不执行 Benchmark 和 Cache Service；不模拟 tunnel 代理模式、`/cluster-proxy` 和 GGUF 解析。
- embedding 为固定向量，rerank 保持输入顺序，语音为 0.25 秒静音。
- 模型指标在模型运行约 30 秒后出现，与真实 Worker 一致。
- 并非所有 backend/布局组合都已在真实 Server 上验证。

### 本地开发

需要 Python 3.11+。

```bash
pip install -e '.[dev]'
ruff check workersim scripts tests
pytest -q
workersim --server-url http://<server> --workers 2 --dry-run
```

发布流程：[发布指南](docs/publishing.md)。

## 许可证

见 [LICENSE](LICENSE)。派生自 GPUStack 的代码保留其[原始许可证](workersim/_vendor/LICENSE-GPUStack.txt)和[署名说明](workersim/_vendor/NOTICE.md)。
