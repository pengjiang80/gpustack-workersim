# 原生 Worker：独立 IP、混合卡型与 CI 验证

日期：2026-12-17。被测对象为工作区中尚未提交的原生模式改动，镜像用 `Dockerfile.native`
本地构建。Server 为未修改的 `gpustack/gpustack:v2.3.1`（提交 `458030e`，本地镜像 ID
`sha256:2573799f…5d0f6a`）。

| 项目 | 配置 |
| --- | --- |
| 主机 | Spheron CPU VM，16 vCPU、62 GiB，Ubuntu 24.04.5，Docker 29.9.2，Python 3.12.3 |
| 构建 | `docker build -f Dockerfile.native -t workersim-native:lab .`，构建时校验上游版本、提交及源码哈希 |
| 单元测试 | 仓库 `.venv`，`ulimit -n 65536`，运行时没有其他 WorkerSim 集群 |

## 需求与结论

| 需求 | 实现 | 验证结果 |
| --- | --- | --- |
| 每个 Worker 使用独立 IP，主机网络由启动过程自动配置，之后降权运行；日常测试仍用共享 IP | `--worker-ip-cidr`。容器以 root 启动，在专用 dummy 网卡 `workersim0` 上补齐 `/32` 地址；`--privileged` 时还会预留端口，然后切换到 UID 10001 再启动 Worker。`network-down` 删除这些地址。不加该参数即为共享 IP | 冒烟测试：4 个 Worker 得到 4 个 IP，端口均为 20100。全量：200 个 IP，端口均为 20100，`workersim0` 上 200 个地址。容器内只有 `docker-init` 是 root，supervisor 和 200 个 Worker 为 UID 10001 |
| 不写 YAML，用命令行灵活定义卡型、卡数和标签 | 可重复的 `--group 预设:台数x卡数,键=值,...`。可覆盖 `gpu-name`、`gpu-memory-gib`、`compute-capability`，`label.键=值` 设置 Worker 标签 | 冒烟测试：H100 2×8、改名为 RTX 3090 的 1×4（24 GiB，CC 8.6）、Ascend 910B4 1×8，卡型、显存和标签均与请求一致。全量：6 组共 1,600 卡，包括改名为 H200 和 L40 的分组，`pool` 标签用于背景模型的 `worker_selector` |
| 便于部署和 CI | `wait`（全部注册、订阅连通；设置 API Key 时还要求 Server 上 Ready）、`status`；`scripts/native_smoke.py`；`.github/workflows/native.yml` 覆盖共享 IP 和独立 IP 两种模式 | 两种模式的冒烟测试均通过：Worker 就绪、卡型和标签一致、进程为 UID 10001、模型调度到 Running 且网关返回结果。PR #6 的 GitHub Actions 中两种模式均通过（各约 2 分钟） |

## 测试记录

| 测试 | 结果 |
| --- | --- |
| 单元测试（Linux） | 首轮 1 例失败，修正后 159 passed / 3 skipped。加入端口探测修复及测试后 **160 passed / 3 skipped**，ruff 无告警 |
| 冒烟测试，共享 IP | 通过。4 个 Worker 共用 `172.17.0.1`，端口 20100–20103。2 个实例分别监听 40001 和 40021；端口探测修复后重跑为 40001 和 40020，共享 IP 下端口各不相同，符合预期 |
| 冒烟测试，独立 IP | 通过。4 个 Worker 为 `10.250.0.1–4`，端口均为 20100。端口探测修复后重跑：2 个实例分别在 `10.250.0.1`、`10.250.0.2` 上监听 40000，与独立主机一致。两种模式结束后均无残留容器、数据卷和 `workersim0` |
| 全量启动 | 200 个 Worker、1,600 张卡、6 种卡型、200 个 IP，**67 秒**全部就绪（含 6 路订阅）。空闲时 WorkerSim 容器内存 12.1 GiB（约 61 MiB/Worker），CPU 约 0.4 核；Server 3.4 GiB |
| 全量背景负载 | 6 个 TP8 vLLM 部署共 100 个副本，在 800 张不同 GPU 上 Running，约 5.5 分钟。修复后 100 个实例均使用端口 40000，分布在 100 个不同 IP 上，与独立主机一致 |
| 调度压测 | 原生 Worker 复现了 PD 慢调度（三轮原版提交 780–789 秒），并发现提交后成员被改派（三轮均出现）、GPU 重复分配（出现一次）的问题。复现脚本见 [`examples/pd-scheduling`](../examples/pd-scheduling/)，已提交上游 [gpustack#7254](https://github.com/gpustack/gpustack/issues/7254)、[gpustack#7255](https://github.com/gpustack/gpustack/issues/7255) |

## 验证中发现并修复的问题

1. **测试端口冲突。** `tests/test_quickstart.py` 固定使用 32700/32800，VM 上 32800 已被占用。改为 31700/31800。
2. **匿名卷残留。** 原生镜像声明了卷，`docker rm -f` 会留下匿名卷。冒烟脚本与 README 改为 `docker rm -fv`。
3. **独立 IP 下模型端口误判为占用。** 全量部署背景模型时报错
   `No band of 1 consecutive free port(s) available in 40000-40019: only 0 of the 20 ports in the range are free`。
   GPUStack 的 `utils/network.is_port_available` 会额外绑定 `0.0.0.0` 探测端口。所有 Worker 共用一个网络命名空间，
   只要任一 Worker 的引擎占用 `10.250.0.x:p`，其他 Worker 都认为 `p` 被占用。20 个以上实例时端口段即被耗尽，
   缩小规模的预演没有触发。修复：仅在使用 `--worker-ip-cidr` 时，各 Worker 进程把对 `0.0.0.0` 的探测替换为
   探测自身 IP 和 `127.0.0.1`，与独立主机的结果一致，其他地址的探测不变。`utils/network.py` 已加入源码哈希校验。
   新增测试 `test_per_ip_port_probe_ignores_other_workers` 使用真实套接字，在 Linux 上修复前失败、修复后通过，
   macOS 上跳过。

## 运行注意事项

- 单元测试需要 `ulimit -n 65536`，默认 1024 会出现 “Too many open files”。运行时不要启动其他集群，否则控制端口 20099 冲突。
- 长时间实验不要把凭据放在 `/dev/shm`。systemd-logind 的 `RemoveIPC=yes` 会在用户最后一个会话退出时清空该用户的文件。
- 独立 IP 地址在主机重启后失效，容器启动时重新添加。删除容器后用 `network-down` 清理。

## 未覆盖

- 跨主机部署：Server 位于其他主机时需要配置 `ip route` 和云网络路由，本次 Server 与 WorkerSim 同机。
- 真实推理、权重加载与 KV 传输。原生模式只运行 Worker 控制逻辑，引擎和硬件仍为模拟。
