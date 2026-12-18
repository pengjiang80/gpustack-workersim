---
name: gpustack-workersim
description: >-
  Simulate GPU Workers for a GPUStack cluster with GPUStack WorkerSim, on a
  CPU-only Linux Docker host. Picks the WorkerSim image that matches the
  GPUStack Server version, learns that image's options from the image itself,
  previews the fleet, starts native Workers (real GPUStack Worker code, for
  scheduling and PD placement tests) or protocol-mode Workers (large fleets,
  /scale and /fault tests), waits for readiness, runs the end-to-end smoke test
  and tears everything down. Use when the user asks to add simulated or fake
  Workers / GPUs to GPUStack, test scheduling or PD placement without GPUs,
  reproduce a scheduling delay, load-test a GPUStack Server with many Workers,
  or mentions workersim. Chinese triggers: "模拟 Worker", "模拟 GPU",
  "workersim", "给 GPUStack 加假 Worker", "测调度", "压测 GPUStack Server".
---

# GPUStack WorkerSim

WorkerSim registers simulated Workers with an unmodified GPUStack Server. The Server
makes real scheduling decisions; GPUs, model downloads and inference are simulated.

**WorkerSim follows GPUStack releases, and its options change between versions. This
skill therefore does not list versions, flags or presets. Get them from the published
images and from the docs at the image's source tag, as described below.** If anything
in this file disagrees with the image's own `--help` or the README at its tag, trust
the image and the README.

All helper commands run from this skill's directory:
`python3 scripts/workersim_helper.py <command>`. It needs only Python 3 and, for
`inspect`, Docker.

## Rules

1. **Test clusters only.** Never point WorkerSim at a production GPUStack cluster.
   Simulated Workers receive real scheduling and will absorb real deployments. If the
   user cannot confirm the cluster is a test cluster, stop and ask.
2. **Version match first.** Native mode runs one exact GPUStack release and refuses any
   other. Never substitute an image built for a different GPUStack version in native
   mode. Protocol mode only warns on a mismatch; use a mismatched protocol image only if
   the user accepts that behaviour may differ, and say so in the result.
3. **Credentials.** Pass the cluster registration token and an admin API key through
   environment variables (`-e GPUSTACK_REGISTRATION_TOKEN`, `-e GPUSTACK_API_KEY`), never
   as command-line arguments or in YAML. Do not print them.
4. **Approval.** Show the resolved fleet (the `--dry-run` output) and the exact
   `docker run` command, and get the user's OK before starting containers, adding host
   network aliases, or removing containers and volumes. Read-only steps (`versions`,
   `inspect`, `docs`, `doctor`, `--dry-run`, `status`) run freely.
5. **Clean up** what you started: containers, their volumes, and per-Worker IP aliases.

## Step 1: Host and Server

- WorkerSim needs a **Linux amd64 host with Docker** and host networking. A Mac or
  Windows desktop does not work. Run `doctor` on the host. If the user has no host,
  offer a cloud VM (for example with the `spheron-vm` or `nebius-preemptible-gpu`
  skill: a CPU VM is enough; plan about 60 MiB RAM per native Worker plus the Server).
- Get the GPUStack Server URL (root URL, without `/v2`) and its version:

```bash
python3 scripts/workersim_helper.py versions --server-url "$SERVER_URL"   # or --gpustack <version>
```

  If the Server needs auth for `/version`, export `GPUSTACK_API_KEY` first, or ask
  the user for the version shown in the UI.
- If the user has no Server, the smoke test in Step 6 starts a throwaway one, or start one
  as documented for that GPUStack version.

## Step 2: Choose the mode and image

| Mode | Use for | Image tag pattern |
|---|---|---|
| **native** (default for scheduling) | Scheduling / PD placement tests, reproducing Server-side delays. Each Worker runs the release's real Worker code in its own process. | `<workersim>-native-gpustack<gpustack>` |
| **protocol** | Many Workers on little RAM, Server load tests, `/scale` (take Workers offline) and `/fault` (fail an instance). Lightweight reimplementation of the Worker protocol. | `<workersim>-gpustack<gpustack>` |

`versions` prints the newest exact match per mode, or `NO matching image` with the
nearest ones. With no native match, tell the user that this GPUStack version is not
supported yet; offer protocol mode (with the mismatch caveat) or waiting for a WorkerSim
release. Use the full compatibility tag, not `latest` or the short alias.

## Step 3: Learn this image's interface

Do this every time; do not rely on memory or on another version's commands.

```bash
python3 scripts/workersim_helper.py inspect --image <full image>   # version, presets, flags, ops commands
python3 scripts/workersim_helper.py docs --image <full image>      # README/guides/release notes at its tag
python3 scripts/workersim_helper.py docs --image <full image> --fetch README.md
```

Read the README section for the chosen mode (native: also `docs/native-worker.md`) and
the release notes. Build commands from them. Pay attention to:
- networking: a shared Worker IP, or one IP per Worker (`--worker-ip-cidr` in current
  releases) which needs root plus `NET_ADMIN` or `--privileged`, and a route from a
  Server on another host;
- privileges, ulimits and the state volume the README asks for;
- how readiness is checked and how the fleet is torn down.

## Step 4: Preview, then start

1. Translate the user's request into fleet options: Worker count, hardware preset per
   group (`--list-profiles` in `inspect` output), GPUs per Worker, renamed cards, and
   labels for `worker_selector`. For mixed hardware use one group per hardware type.
2. Run the README's command with `--network none` and `--dry-run` appended. It needs no
   token and starts nothing. Show the user the resolved Workers, devices, IPs and ports.
3. Check the plan against the host: free ports for the listed ranges, about 60 MiB RAM
   per native Worker, and an open-file limit as the README asks.
   - The Worker IP must be reachable **from the Server**. Never use a loopback address when the
     Server runs in a bridge-network container on the same host; use the host's address
     or the Docker bridge gateway. Otherwise Workers register, then turn `unreachable`.
   - Worker names default to the host name. If Workers with the same names are still
     registered (an earlier fleet whose volume was removed), registration fails with
     HTTP 409: delete those Workers on the Server, keep the old state volume, or set a
     different `--worker-name`.
   - A second fleet on the same host needs its own ports and control port (see the
     README).
4. After approval, start the container exactly as the README shows for that mode, with
   the token (and API key if labels or Server-side readiness are needed) in the
   environment. Use a dedicated container name and state volume per fleet.

## Step 5: Wait, verify, operate

- **Readiness**: use the readiness command from `inspect` / the README (native mode:
  a `wait` command run with `docker exec` inside the container; protocol mode: the local
  status endpoint). Do not report success until it passes. On failure, show the
  container logs (`docker logs --tail 100 <name>`) and the status output.
- **Verify on the Server**: Workers are Ready in the cluster with the expected GPU
  count, names and labels (UI, or `GET /v2/workers` with the API key).
- **Operate**: status/inspection commands from the README; in protocol mode, `/scale`
  and `/fault` on the local control port. Native mode has no `/scale` or `/fault`.
- Deployments on simulated Workers go through the normal lifecycle and answer through the
  gateway with synthetic responses. Throughput and latency are not benchmarks.

## Step 6: End-to-end smoke test

To check a host, an image or a GPUStack version end to end, clone the source at the
image's tag (`docs` prints the command) and run the smoke script from the README's CI
section, for example `python3 scripts/native_smoke.py --image <full image>`. It starts a
throwaway Server and a mixed fleet, schedules a model, calls the gateway, and removes
everything it started. Run it on the Linux Docker host, not against the user's cluster.

## Step 7: Tear down

Follow the README's tear-down for the mode: remove the container and its volume, and,
after per-Worker IPs, run the network clean-up command it lists. Then confirm with
`doctor` that no WorkerSim containers remain and, on the Server, that the simulated
Workers are gone or shown unavailable (delete them in the UI if the user wants a clean
cluster).

## Maintaining this skill

This skill lives in the WorkerSim repository so it changes in the same pull request as
WorkerSim. Releases need no change here as long as the image tag pattern stays
`<workersim>[-native]-gpustack<gpustack>`. Update this file only when the workflow
changes: a new mode, a different readiness or tear-down mechanism, or a new tag scheme
(then also update `TAG_RE` in `scripts/workersim_helper.py`). `tests/test_skill.py`
fails if a WorkerSim or GPUStack version number is written into this file.
