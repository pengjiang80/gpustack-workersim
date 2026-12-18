"""Operator helpers for native fleets: Server-side labels and readiness checks.

Stdlib only and thread-free, because the supervisor forks Workers after importing it.
"""

import json
import ssl
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode

HTTP_TIMEOUT = 5
LABEL_RETRY_SECONDS = 5


def request(url, api_key=None, body=None, verify=True, timeout=HTTP_TIMEOUT):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method="GET" if data is None else "POST")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if api_key:
        req.add_header("Authorization", f"Bearer {api_key}")
    context = ssl._create_unverified_context() if url.startswith("https:") and not verify else None
    with urllib.request.urlopen(req, timeout=timeout, context=context) as response:
        raw = response.read()
    return json.loads(raw) if raw else None


def describe_error(exc) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code} {exc.reason}"
    if isinstance(exc, urllib.error.URLError):
        return str(exc.reason)
    return f"{type(exc).__name__}: {exc}"


class LabelSync:
    """Apply each group's labels once its Workers have registered.

    Native Workers report only built-in labels (os, arch, worker-name), as real ones do.
    Custom labels are an operator action; this uses the same Server API as the UI.
    """

    def __init__(self, config, api_key):
        self.url = config.server.url.rstrip("/") + "/v2/workers/labels"
        self.verify = config.server.verify_ssl
        self.api_key = api_key
        self.applied = set()
        needed = any(group.labels for group in config.worker_groups)
        self.error = f"{config.server.api_key_env} is not set" if needed and not api_key else None
        self.next_attempt = 0.0

    def state(self, worker_id, labels) -> str:
        if not labels:
            return "none"
        return "applied" if worker_id in self.applied else "pending"

    def step(self, targets, now=None, post=request) -> bool:
        """Send one batch per label set; ``targets`` yields (worker_id, labels)."""
        now = time.monotonic() if now is None else now
        if not self.api_key or now < self.next_attempt:
            return False
        batches = {}
        for worker_id, labels in targets:
            if labels and worker_id and worker_id not in self.applied:
                batches.setdefault(tuple(sorted(labels.items())), []).append(worker_id)
        if not batches:
            return False
        self.next_attempt = now + LABEL_RETRY_SECONDS
        for labels, ids in batches.items():
            try:
                post(
                    self.url,
                    self.api_key,
                    {"worker_ids": sorted(ids), "labels": dict(labels)},
                    self.verify,
                )
            except Exception as exc:
                self.error = f"label update failed: {describe_error(exc)}"
                return True
            self.applied.update(ids)
        self.error = None
        return True


def fetch_status(port: int, timeout=HTTP_TIMEOUT) -> dict:
    return request(f"http://127.0.0.1:{port}/status", timeout=timeout)


def local_problems(status: dict) -> list[str]:
    """Why the supervisor does not report the whole fleet as ready yet."""
    workers = status.get("workers", [])
    problems = []
    if len(workers) < status["target"]:
        problems.append(f"{len(workers)}/{status['target']} Workers started")
    counts = {}
    for worker in workers:
        watches = worker.get("watch_states") or {}
        if not worker.get("online"):
            reason = "offline"
        elif not worker.get("registered"):
            reason = "registering"
        elif not watches or not all(watches.values()):
            reason = "connecting watches"
        elif worker.get("labels") == "pending":
            reason = "awaiting labels"
        else:
            continue
        counts[reason] = counts.get(reason, 0) + 1
    problems += [f"{count} {reason}" for reason, count in counts.items()]
    if counts.get("awaiting labels") and status.get("labels_error"):
        problems.append(status["labels_error"])
    return problems


def server_states(status: dict, api_key: str, get=request) -> dict:
    """Server-side state of this fleet's Workers, by name."""
    names = {w["name"] for w in status["workers"]}
    base = status["server_url"].rstrip("/") + "/v2/workers?"
    states, page = {}, 1
    while True:
        data = get(
            base + urlencode({"page": page, "perPage": 100}),
            api_key,
            None,
            status.get("verify_ssl", True),
        )
        for item in data.get("items") or []:
            if item.get("name") in names:
                states[item["name"]] = item.get("state")
        if page >= (data.get("pagination") or {}).get("totalPage", 1):
            return states
        page += 1


def server_problems(status: dict, api_key: str, get=request) -> list[str]:
    states = server_states(status, api_key, get)
    pending = sorted(w["name"] for w in status["workers"] if states.get(w["name"]) != "ready")
    if not pending:
        return []
    first = pending[0]
    return [
        f"{len(pending)} not ready on the Server (e.g. {first}: {states.get(first, 'missing')})"
    ]


def wait(
    port,
    timeout,
    api_key=None,
    interval=2.0,
    fetch=fetch_status,
    get=request,
    out=print,
    clock=time.monotonic,
    sleep=time.sleep,
) -> int:
    """Block until every Worker is registered, watching, labelled and (with an API key)
    reported ready by the Server. Returns a process exit code."""
    deadline = clock() + timeout
    last = None
    if not api_key:
        out("GPUSTACK_API_KEY is not set: checking the supervisor only, not Server state")
    while True:
        try:
            status = fetch(port)
            problems = local_problems(status)
            if not problems and api_key:
                problems = server_problems(status, api_key, get)
        except (OSError, ValueError, KeyError) as exc:
            status, problems = None, [f"supervisor not answering: {describe_error(exc)}"]
        if not problems:
            out(f"ready: {len(status['workers'])} Workers")
            return 0
        message = "; ".join(problems)
        if message != last:
            out(f"waiting: {message}")
            last = message
        if clock() >= deadline:
            out(f"timed out: {message}")
            return 1
        sleep(interval)
