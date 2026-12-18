#!/usr/bin/env python3
"""Version-aware helper for the gpustack-workersim agent skill (stdlib only).

Nothing here hardcodes a WorkerSim or GPUStack version. Compatibility comes from the
published image tags ({workersim}[-native]-gpustack{gpustack}), and options come from
the image itself, so the skill keeps working as WorkerSim follows new GPUStack releases.

  versions [--gpustack X | --server-url URL] [--mode native|protocol]
  inspect  --image IMAGE      what this image supports: version, presets, flags, ops
  docs     --image IMAGE      README/docs/release notes for the image's source tag
  doctor                      is this host a usable Linux Docker host
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple

DEFAULT_REPO = os.environ.get("WORKERSIM_IMAGE_REPO", "gpustack/workersim")
SOURCE_REPO = os.environ.get("WORKERSIM_SOURCE_REPO", "pengjiang80/gpustack-workersim")
DOCS = ("README.md", "README.zh-CN.md", "docs/native-worker.md")
TAG_RE = re.compile(r"^(?P<ws>\d+\.\d+\.\d+)(?P<native>-native)?-gpustack(?P<gs>\d+\.\d+\.\d+\S*)$")
UA = "gpustack-workersim-skill"


def vkey(version: str) -> Tuple:
    """Sort key for 2.3.1, 2.3.1rc1 or 2.3.1-rc1: numbers first, then a pre-release suffix."""
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)[-.]?(.*)$", version)
    if not m:
        return (0, 0, 0, 0, version)
    major, minor, patch, rest = int(m[1]), int(m[2]), int(m[3]), m[4]
    # A final release sorts after its pre-releases.
    return (major, minor, patch, 0 if rest else 1, rest)


def normalize(version: str) -> str:
    return version.strip().lstrip("vV")


def http_json(url: str, headers: Optional[Dict[str, str]] = None, timeout: int = 20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def list_tags(repo: str) -> List[str]:
    url = f"https://hub.docker.com/v2/repositories/{repo}/tags?page_size=100"
    names: List[str] = []
    while url:
        data = http_json(url)
        names += [t["name"] for t in data.get("results", [])]
        url = data.get("next")
    return names


def parse_tags(names: List[str]) -> List[Dict[str, object]]:
    rows = []
    for name in names:
        m = TAG_RE.match(name)
        if m:
            rows.append(
                {
                    "tag": name,
                    "workersim": m["ws"],
                    "gpustack": m["gs"],
                    "mode": "native" if m["native"] else "protocol",
                }
            )
    rows.sort(key=lambda r: (vkey(r["gpustack"]), vkey(r["workersim"]), r["mode"]), reverse=True)
    return rows


def pick(rows: List[Dict[str, object]], gpustack: str, mode: str) -> Dict[str, object]:
    """Newest WorkerSim build for this GPUStack version and mode, else the nearest older one."""
    want = normalize(gpustack)
    same_mode = [r for r in rows if r["mode"] == mode]
    exact = [r for r in same_mode if r["gpustack"] == want]
    if exact:
        best = max(exact, key=lambda r: vkey(r["workersim"]))
        return {"match": "exact", "image": best}
    older = [r for r in same_mode if vkey(r["gpustack"]) < vkey(want)]
    newer = [r for r in same_mode if vkey(r["gpustack"]) > vkey(want)]
    result: Dict[str, object] = {"match": "none"}
    if older:
        result["nearest_older"] = max(
            older, key=lambda r: (vkey(r["gpustack"]), vkey(r["workersim"]))
        )
    if newer:
        lowest = min(vkey(r["gpustack"]) for r in newer)
        result["nearest_newer"] = max(
            (r for r in newer if vkey(r["gpustack"]) == lowest), key=lambda r: vkey(r["workersim"])
        )
    return result


def server_version(server_url: str) -> Dict[str, object]:
    base = server_url.rstrip("/")
    if base.endswith("/v2"):
        base = base[:-3]
    headers = {}
    key = os.environ.get("GPUSTACK_API_KEY")
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return http_json(base + "/version", headers=headers, timeout=15)


def cmd_versions(args) -> int:
    gpustack = normalize(args.gpustack) if args.gpustack else None
    if args.server_url:
        try:
            info = server_version(args.server_url)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            print(f"Could not read {args.server_url}/version: {exc}", file=sys.stderr)
            print(
                "Ask the user for the GPUStack version,"
                " or set GPUSTACK_API_KEY if the Server needs auth.",
                file=sys.stderr,
            )
            return 1
        gpustack = normalize(str(info.get("version", "")))
        print(f"GPUStack Server: {info.get('version')} (commit {info.get('git_commit', '?')})")
    try:
        rows = parse_tags(list_tags(args.repo))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(f"Could not list Docker Hub tags for {args.repo}: {exc}", file=sys.stderr)
        return 1
    if args.json:
        out = {"repo": args.repo, "images": rows}
        if gpustack:
            out["gpustack"] = gpustack
            out["pick"] = {m: pick(rows, gpustack, m) for m in ("native", "protocol")}
        print(json.dumps(out, indent=2))
        return 0
    print(f"Published images in {args.repo} (newest GPUStack first):")
    print(f"  {'GPUStack':<12} {'WorkerSim':<10} {'mode':<9} image")
    for r in rows:
        print(f"  {r['gpustack']:<12} {r['workersim']:<10} {r['mode']:<9} {args.repo}:{r['tag']}")
    if not gpustack:
        return 0
    print()
    status = 0
    for mode in [args.mode] if args.mode else ["native", "protocol"]:
        res = pick(rows, gpustack, mode)
        if res["match"] == "exact":
            print(f"{mode:<8} for GPUStack {gpustack}: {args.repo}:{res['image']['tag']}")
            continue
        status = 2
        print(f"{mode:<8} for GPUStack {gpustack}: NO matching image.")
        for k in ("nearest_older", "nearest_newer"):
            if k in res:
                r = res[k]
                print(
                    f"         {k.replace('_', ' ')}: {args.repo}:{r['tag']}"
                    f" (built for GPUStack {r['gpustack']})"
                )
        if mode == "native":
            print(
                "         Native mode refuses a different GPUStack release;"
                " do not substitute another image."
            )
        else:
            print(
                "         Protocol mode only warns on a mismatch,"
                " but behaviour may differ from this Server."
            )
    return status


def run(cmd: List[str], timeout: int = 300) -> Tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return 127, f"{cmd[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"
    return p.returncode, (p.stdout + p.stderr).strip()


def image_ref(image: str, repo: str) -> str:
    """A bare tag means a tag of --repo; anything with ':' or '/' is a full image name."""
    return image if (":" in image or "/" in image) else f"{repo}:{image}"


def cmd_inspect(args) -> int:
    image = image_ref(args.image, args.repo)
    base = ["docker", "run", "--rm", "--network", "none", image]
    code, out = run(["docker", "image", "inspect", image])
    if code != 0:
        print(f"Pulling {image} ...", file=sys.stderr)
        code, out = run(["docker", "pull", "-q", image], timeout=1800)
        if code != 0:
            print(out, file=sys.stderr)
            return 1
    sections = [
        ("Version", ["--version"]),
        ("Hardware presets (--list-profiles)", ["--list-profiles"]),
        ("Fleet options (--dry-run --help)", ["--dry-run", "--help"]),
    ]
    code, labels = run(["docker", "image", "inspect", "-f", "{{json .Config.Labels}}", image])
    if code == 0 and labels not in ("", "null"):
        print("== OCI labels")
        print(labels)
    entry = run(["docker", "image", "inspect", "-f", "{{json .Config.Entrypoint}}", image])[1]
    native = "workersim.native" in entry
    if native:
        sections += [
            (f"Running-fleet command: {c} --help", [c, "--help"])
            for c in ("status", "wait", "network-down")
        ]
    else:
        sections += [("Protocol subcommands (--help)", ["--help"])]
    print(f"== Image {image} ({'native' if native else 'protocol'} mode; entrypoint {entry})")
    for title, extra in sections:
        code, out = run(base + extra)
        if extra == ["--list-profiles"]:
            out = compact_json_list(out)
        print(f"\n== {title}")
        print(out if out else f"(no output, exit {code})")
    if native:
        print(
            "\nRun the running-fleet commands as:"
            " docker exec <container> python -m workersim.native <command>"
        )
    return 0


def compact_json_list(text: str) -> str:
    """One JSON object per line; images differ in how they pretty-print presets."""
    try:
        data = json.loads(text)
    except ValueError:
        return text
    if not isinstance(data, list):
        return text
    return "\n".join(json.dumps(item, separators=(",", ":")) for item in data)


def source_tag(image: str) -> Optional[str]:
    tag = image.rsplit(":", 1)[-1] if ":" in image else image
    m = TAG_RE.match(tag)
    return f"v{m['ws']}-gpustack{m['gs']}" if m else None


def cmd_docs(args) -> int:
    tag = args.ref or source_tag(args.image or "")
    if not tag:
        print(
            "Pass --image with a full tag like <workersim>-native-gpustack<version>,"
            " or --ref <git tag>.",
            file=sys.stderr,
        )
        return 1
    raw = f"https://raw.githubusercontent.com/{SOURCE_REPO}/{urllib.parse.quote(tag)}"
    m = re.match(r"^v(\d+\.\d+\.\d+)", tag)
    files = list(DOCS) + ([f"docs/releases/{m[1]}.md"] if m else [])
    if args.fetch:
        try:
            req = urllib.request.Request(f"{raw}/{args.fetch}", headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as resp:
                sys.stdout.write(resp.read().decode("utf-8", "replace"))
        except urllib.error.URLError as exc:
            print(f"Could not fetch {args.fetch} at {tag}: {exc}", file=sys.stderr)
            return 1
        return 0
    print(f"Source tag: {tag}  (https://github.com/{SOURCE_REPO}/tree/{tag})")
    for f in files:
        print(f"  {f:<28} {raw}/{f}")
    print(
        f"Clone for scripts such as native_smoke.py: git clone --depth 1 --branch {tag} https://github.com/{SOURCE_REPO}.git"
    )
    return 0


def cmd_doctor(args) -> int:
    ok = True

    def line(name: str, good: bool, detail: str) -> None:
        nonlocal ok
        ok &= good
        print(f"{'ok ' if good else 'NO '} {name:<14} {detail}")

    line(
        "os/arch",
        platform.system() == "Linux" and platform.machine() in ("x86_64", "amd64"),
        f"{platform.system()} {platform.machine()}"
        " (images are Linux amd64; host networking needs a Linux host)",
    )
    if not shutil.which("docker"):
        line("docker", False, "not installed (Ubuntu: curl -fsSL https://get.docker.com | sudo sh)")
        return 1
    code, out = run(
        [
            "docker",
            "info",
            "--format",
            "{{.ServerVersion}} {{.OSType}}/{{.Architecture}} cpus={{.NCPU}} mem={{.MemTotal}}",
        ],
        timeout=30,
    )
    line(
        "docker daemon",
        code == 0,
        out
        if code == 0
        else f"{out[-200:]} (permission? try sudo or add the user to the docker group)",
    )
    if code == 0:
        parts = dict(p.split("=") for p in out.split() if "=" in p)
        mem_gib = int(parts.get("mem", "0")) / 2**30
        print(
            f"    memory       {mem_gib:.1f} GiB;"
            " plan ~60 MiB per native Worker plus the Server if it runs here"
        )
        code, ps = run(["docker", "ps", "-a", "--format", "{{.Names}}\t{{.Image}}\t{{.Status}}"])
        mine = [r for r in ps.splitlines() if args.repo in r or "gpustack/gpustack" in r]
        print(
            "    containers   "
            + ("; ".join(mine) if mine else "no WorkerSim or GPUStack containers")
        )
    for env in ("GPUSTACK_REGISTRATION_TOKEN", "GPUSTACK_TOKEN", "GPUSTACK_API_KEY"):
        print(f"    {env:<28} {'set' if os.environ.get(env) else 'not set'}")
    return 0 if ok else 1


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument(
        "--repo",
        default=DEFAULT_REPO,
        help=f"Docker Hub image repository (default {DEFAULT_REPO})",
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("versions", help="List published images and pick one for a GPUStack version")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--gpustack", help="GPUStack Server version, e.g. 2.3.1")
    g.add_argument("--server-url", help="Read the version from the Server's /version")
    s.add_argument("--mode", choices=["native", "protocol"])
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_versions)
    s = sub.add_parser("inspect", help="Show what an image supports (pulls it if needed)")
    s.add_argument("--image", required=True, help="Full image or just a tag of --repo")
    s.set_defaults(func=cmd_inspect)
    s = sub.add_parser("docs", help="Docs and release notes matching an image")
    s.add_argument("--image", help="Image or tag, e.g. <ws>-native-gpustack<version>")
    s.add_argument("--ref", help="Git tag or branch instead of --image")
    s.add_argument("--fetch", metavar="PATH", help="Print one file at that tag, e.g. README.md")
    s.set_defaults(func=cmd_docs)
    s = sub.add_parser("doctor", help="Check that this host can run WorkerSim")
    s.set_defaults(func=cmd_doctor)
    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
