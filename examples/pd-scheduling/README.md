# PD group scheduling at 200 Workers

Reproduces slow prefill/decode (PD) group scheduling on an unmodified
`gpustack/gpustack:v2.3.1` Server with 200 native Workers (1,600 simulated GPUs). Runs on
one Linux Docker host. 16 vCPU / 64 GB is enough. It needs only Python 3 (standard library)
and the Docker CLI.

| File | Purpose |
|---|---|
| `pd_sched_repro.py` | Starts the Server and fleet, deploys the workload, times the PD group and checks placements |
| `pdrepro_patch.py`, `pdrepro.pth` | Opt-in Server diagnostics (`probe`) and experimental fixes (`gate`, `guard`, `memo`) |

## Run

```bash
cd examples/pd-scheduling
python3 pd_sched_repro.py --out results up      # Server + 200 x 8-GPU Workers, one IP each (~70 s)
python3 pd_sched_repro.py --out results base    # 6 background models, 100 TP8 replicas (~6 min)
python3 pd_sched_repro.py --out results pd stock --wait-running
python3 pd_sched_repro.py --out results down    # containers, volumes, Worker IPs, credentials
```

`up` starts the Server on `127.0.0.1:8080` and one privileged WorkerSim container with
`--worker-ip-cidr 10.250.0.0/22`. The fleet has 50 B300, 50 H200, 20 L40, 20 H100,
10 RTX PRO 6000 and 50 B200 Workers, labelled `pool=<type>`. For a quick check, run
`up --scale 0.1` (20 Workers) and then `pd` without `base`: the group commits after two
solves in about 80 s. At that scale `base` leaves at most 3 free Workers of one GPU type,
so the 5 prefill members cannot be placed and the group is retried indefinitely.
It pulls `gpustack/gpustack:v2.3.1` and `gpustack/workersim:0.1.6-native` if they are
missing. `up --fleet-image IMAGE` uses another build, such as one made from
`Dockerfile.native`.

`pd NAME` sends one 5-prefill / 3-decode / 1-router vLLM model
(`deepseek-ai/DeepSeek-V4.1-Flash-1017`, TP8, spread, no Worker selector) and writes
`results/NAME/result.json`:

- `commit_s`: time from `POST /v2/models` until every GPU member is bound;
- `placed_s`: one entry per group solve;
- `integrity`: members that changed Worker, GPU types per role and GPUs held by more than
  one instance.

Delete a PD model with `delete NAME` before deploying the next one.

## Diagnostics and experimental fixes

```bash
python3 pd_sched_repro.py --out results server --patch probe          # logs only
python3 pd_sched_repro.py --out results server --patch gate,guard,memo
python3 pd_sched_repro.py --out results server                        # back to stock
```

`server` recreates the Server on the same data and volume. The patch files are mounted
read-only and do nothing unless `PDREPRO_PATCH` is set. The image is not modified.

| Mode | Effect |
|---|---|
| `probe` | INFO logs for discarded group plans, solve time and pretrained-config reads, single-path moves of placed instances, and PUTs that change an instance's Worker |
| `gate` | Start a group solve only when no GPU member is still PENDING |
| `guard` | Drop a dequeued item whose instance is already on a Worker, except the 3-minute SCHEDULED rule |
| `memo` | Reuse pretrained-config reads for `PDREPRO_MEMO_TTL` seconds (default 300) |

Credentials stay in `~/.pd-repro` (mode 0700, removed by `down`). Results contain no
credentials.

## Reference results

200 Workers, 100 background replicas, stock v2.3.1 Server:

| Server | Commit | Group solves | All 9 Running |
|---|---:|---:|---:|
| stock (3 runs) | 780–789 s | 2 | ~825 s |
| `gate,guard` | 353 s | 1 | 379 s |
| `gate,guard,memo` | 17 s | 1 | 40 s |

In all three stock runs, some members were moved to other Workers after the group commit.
Reported upstream as [gpustack#7254](https://github.com/gpustack/gpustack/issues/7254)
(re-placement after the group commit) and
[gpustack#7255](https://github.com/gpustack/gpustack/issues/7255) (scheduling time).
