"""PD router membership from Server reconciliation or the static startup snapshot."""

from urllib.parse import unquote

from aiohttp import web


def _static_router(record):
    return (record.model.get("router") or {}).get("membership_update") == "restart"


def _endpoints(peer, worker_id):
    """Pair each local API with the named ports the Server renders for its rank."""
    item = peer.instance
    bands = item.get("named_ports") or {}
    named = {name: band["base"] for name, band in bands.items() if band.get("base") is not None}
    servers = item.get("distributed_servers") or {}
    workloads = servers.get("workloads")
    if workloads is None:
        if item.get("worker_id") == worker_id and peer.port:
            yield peer.port, named
        return
    if worker_id in (servers.get("maintenance_pending_worker_ids") or []):
        return
    width = (bands.get("bootstrap") or {}).get("count", 1)
    for workload in workloads:
        if workload.get("worker_id") != worker_id or workload.get("state") != "running":
            continue
        component = workload.get("component") or {}
        if (
            width == 1
            and component.get("api_port")
            and component.get("ready")
            and not component.get("stop_requested")
        ):
            yield component["api_port"], named
        for rank in workload.get("dp_rank_placements") or []:
            if rank.get("node_rank") != 0 or not rank.get("api_port") or not rank.get("ready"):
                continue
            if width == 1:
                yield rank["api_port"], named
            elif 0 <= rank["dp_rank"] < width:
                yield rank["api_port"], named | {"bootstrap": named["bootstrap"] + rank["dp_rank"]}


def _matches_snapshot(entry, peer, ports):
    item = peer.instance
    # The JSON API emits UTC as Z while the snapshot uses datetime.isoformat().
    restarted = (item.get("last_restart_time") or "").replace("Z", "+00:00")
    return (
        entry.get("id") == item["id"]
        and entry.get("role") == item["role"]
        and entry.get("restart_count") == peer.generation
        and (entry.get("last_restart_time") or "").replace("Z", "+00:00") == restarted
        and entry.get("ports") == ports
    )


def live_peers(record):
    snapshot = None
    if _static_router(record):
        snapshot = {
            (entry.get("ip"), entry.get("port")): entry
            for entry in record.instance.get("router_peer_snapshot") or []
        }
    result = {}
    for node in record.worker.fleet.workers:
        if not node.online:
            continue
        for peer in node.runtime.records.values():
            item = peer.instance
            if (
                peer.phase != "running"
                or item.get("state") != "running"
                or item.get("role") not in ("prefill", "decode")
                or item.get("model_id") != record.instance.get("model_id")
                or item.get("group_id") != record.instance.get("group_id")
                or item.get("draining_since")
                or item.get("deleted_at")
                or peer.generation != (item.get("restart_count") or 0)
            ):
                continue
            for port, named in _endpoints(peer, node.worker_id):
                if snapshot is not None and not _matches_snapshot(
                    snapshot.get((node.ip, port), {}), peer, named
                ):
                    continue
                url = f"http://{node.ip}:{port}"
                result[url] = {
                    "url": url,
                    "worker_type": item["role"],
                    "epoch": (item["id"], peer.generation),
                    "bootstrap_port": named.get("bootstrap"),
                }
    return result


def registered_peers(record):
    live = live_peers(record)
    if _static_router(record):
        return live
    return {
        url: row
        for url, row in record.router_registry.items()
        if url in live and row["epoch"] == live[url]["epoch"]
    }


async def membership(request, record, path):
    if record is None or record.instance.get("role") != "router":
        raise web.HTTPNotFound()
    static = _static_router(record)
    if path == "/workers" and request.method == "GET":
        registry = registered_peers(record) if static else record.router_registry
        rows = [{k: v for k, v in row.items() if k != "epoch"} for row in registry.values()]
        return web.json_response({"workers": rows, "total": len(rows), "simulated": True})
    if static:
        raise web.HTTPMethodNotAllowed(request.method, ["GET"])
    if path == "/workers" and request.method == "POST":
        body = await request.json()
        peer = live_peers(record).get(body.get("url"))
        if not peer or body.get("worker_type") != peer["worker_type"]:
            raise web.HTTPConflict(text="No matching live peer in this model and group")
        if (
            body.get("bootstrap_port") is not None
            and body["bootstrap_port"] != peer["bootstrap_port"]
        ):
            raise web.HTTPConflict(text="Peer bootstrap port does not match its allocation")
        # No outbound requests or arbitrary URLs: only actual local simulated endpoints.
        row = {
            "id": peer["url"],
            "url": peer["url"],
            "worker_type": peer["worker_type"],
            "model_id": body.get("model_id"),
            "epoch": peer["epoch"],
        }
        if peer["bootstrap_port"] is not None:
            row["bootstrap_port"] = peer["bootstrap_port"]
        record.router_registry[peer["url"]] = row
        return web.json_response({"status": "ok", "simulated": True})
    if path.startswith("/workers/") and request.method == "DELETE":
        record.router_registry.pop(unquote(path[len("/workers/") :]), None)
        return web.json_response({"status": "ok", "simulated": True})
    raise web.HTTPMethodNotAllowed(request.method, ["GET", "POST", "DELETE"])
