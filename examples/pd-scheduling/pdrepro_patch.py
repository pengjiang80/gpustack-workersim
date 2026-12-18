"""Opt-in diagnostics and experimental scheduler changes for GPUStack v2.3.1.

pd_sched_repro.py mounts this file and pdrepro.pth into the Server image's site-packages.
It does nothing unless PDREPRO_PATCH lists modes, comma separated:

  probe  INFO logs: why a group placement was fenced, how long each group solve took and
         how many pretrained-config reads it made, and every single-instance placement
         that moves an instance which was already on a Worker ("pdrepro move"), with the
         instances already holding the chosen GPUs; and every PUT /v2/model-instances/{id}
         that changes an instance's Worker ("pdrepro rebind"). Reads happen in a separate
         session and never touch the scheduler's ORM objects after a rollback or commit.
  gate   start a PD group solve only after every GPU member has been evaluated
         (none still PENDING). Experimental fix.
  guard  drop a dequeued item whose instance is already on a Worker (unless it has been
         SCHEDULED for over 3 minutes, which upstream treats as a lost Worker).
         Experimental fix.
  memo   reuse pretrained-config reads for PDREPRO_MEMO_TTL seconds (default 300).
         Experimental fix.

probe changes no decisions. gate, guard and memo change behaviour and exist only to
measure fixes.
"""

import os

MODES = frozenset(m.strip() for m in os.environ.get("PDREPRO_PATCH", "").split(",") if m.strip())


def _install():
    import collections
    import copy
    import importlib.machinery
    import logging
    import sys
    import threading
    import time

    log = logging.getLogger("pdrepro")
    stats_lock = threading.Lock()
    stats = {"reads": 0, "misses": 0, "seconds": 0.0}
    unknown = MODES - {"probe", "gate", "guard", "memo"}
    if unknown:
        print(f"pdrepro: ignoring unknown PDREPRO_PATCH modes {sorted(unknown)}", file=sys.stderr)

    def snapshot():
        with stats_lock:
            return dict(stats)

    def patch_calculator(mod):
        original = mod.get_pretrained_config
        cache = {}
        ttl = float(os.environ.get("PDREPRO_MEMO_TTL", "300"))

        def get_pretrained_config(model, **kwargs):
            key = (
                str(model.source),
                model.huggingface_repo_id,
                model.model_scope_model_id,
                model.local_path,
            )
            with stats_lock:
                stats["reads"] += 1
                hit = cache.get(key) if "memo" in MODES else None
            if hit and time.monotonic() - hit[0] < ttl:
                return copy.deepcopy(hit[1])
            start = time.monotonic()
            config = original(model, **kwargs)
            with stats_lock:
                stats["misses"] += 1
                stats["seconds"] += time.monotonic() - start
                if "memo" in MODES:
                    cache[key] = (time.monotonic(), config)
            return copy.deepcopy(config) if "memo" in MODES else config

        mod.get_pretrained_config = get_pretrained_config

    def patch_scheduler(mod):
        fields = (
            "restart_count",
            "worker_id",
            "model_id",
            "group_id",
            "spec_digest",
            "has_workloads",
            "member_worker_ids",
            "state",
        )
        original_lock = mod._lock_scheduling_admission

        async def lock_scheduling_admission(session, model, expected, candidates, instances=None):
            # The original rolls back on a fence, which expires every ORM object in the
            # session: read everything needed for the report before calling it.
            model_id, model_name = model.id, model.name
            before = {row.id: (row.name, mod._scheduling_identity(row)) for row in expected}
            result = await original_lock(session, model, expected, candidates, instances=instances)
            if result is not None or "probe" not in MODES:
                return result
            kind = "group" if len(before) > 1 else "single-instance"
            try:
                async with mod.async_session() as fresh:
                    rows = await mod.ModelInstance.all_by_field(fresh, "model_id", model_id)
                    current = {row.id: mod._scheduling_identity(row) for row in rows}
                changes = []
                for row_id, (name, old) in before.items():
                    new = current.get(row_id)
                    if new is None:
                        changes.append(f"{name} deleted")
                        continue
                    changes += [
                        f"{name} {field} {getattr(a, 'value', a)}->{getattr(b, 'value', b)}"
                        for field, a, b in zip(fields, old, new, strict=False)
                        if a != b
                    ]
                log.info(
                    "pdrepro fence: model %s %s placement discarded; %d member change(s): %s",
                    model_name,
                    kind,
                    len(changes),
                    "; ".join(changes) or "none (a Worker failed admission)",
                )
            except Exception as e:  # diagnostics must never break scheduling
                log.info("pdrepro fence: model %s %s (diff failed: %s)", model_name, kind, e)
            return result

        mod._lock_scheduling_admission = lock_scheduling_admission

        original_apply = mod.apply_candidate_to_instance

        async def apply_candidate_to_instance(session, model, model_instance, candidate, **kw):
            # Only the single-instance path commits here; the group path passes commit=False.
            if (
                "probe" not in MODES
                or not kw.get("commit", True)
                or model_instance.worker_id is None
            ):
                return await original_apply(session, model, model_instance, candidate, **kw)
            model_name, name, row_id = model.name, model_instance.name, model_instance.id
            source = f"{model_instance.worker_name} gpu {model_instance.gpu_indexes}"
            state = getattr(model_instance.state, "value", model_instance.state)
            target_id, target = candidate.worker.id, candidate.worker.name
            gpus = list(candidate.gpu_indexes or [])
            accepted = await original_apply(session, model, model_instance, candidate, **kw)
            if not accepted:
                return accepted
            try:
                async with mod.async_session() as fresh:
                    rows = await mod.ModelInstance.all_by_field(fresh, "worker_id", target_id)
                    holders = sorted(
                        row.name
                        for row in rows
                        if row.id != row_id and set(row.gpu_indexes or []) & set(gpus)
                    )
                log.info(
                    "pdrepro move: model %s instance %s (%s) moved from %s to %s gpu %s; "
                    "other instances on those GPUs: %s",
                    model_name, name, state, source, target, gpus, ", ".join(holders) or "none",
                )
            except Exception as e:  # diagnostics must never break scheduling
                log.info(
                    "pdrepro move: model %s instance %s (lookup failed: %s)", model_name, name, e
                )
            return accepted

        mod.apply_candidate_to_instance = apply_candidate_to_instance

        cls = mod.Scheduler
        original_one = cls._schedule_one

        async def schedule_one(self, instance):
            if "guard" in MODES:
                async with mod.async_session() as fresh:
                    row = await mod.ModelInstance.one_by_id(fresh, instance.id)
                    if row is not None and row.worker_id is not None:
                        age = mod.datetime.now(mod.timezone.utc) - row.updated_at.replace(
                            tzinfo=mod.timezone.utc
                        )
                        lost = (
                            row.state == mod.ModelInstanceStateEnum.SCHEDULED
                            and age > mod.timedelta(minutes=3)
                        )
                        if not lost:
                            model = await mod.Model.one_by_id(fresh, row.model_id)
                            log.info(
                                "pdrepro guard: model %s instance %s already %s on %s; "
                                "queue item dropped",
                                model.name if model else row.model_id,
                                row.name,
                                getattr(row.state, "value", row.state),
                                row.worker_name,
                            )
                            return
            return await original_one(self, instance)

        cls._schedule_one = schedule_one
        original_try = cls._try_schedule_group

        async def try_schedule_group(
            self, session, model, model_instance, workers, model_instances
        ):
            group = [
                i
                for i in model_instances
                if i.model_id == model.id
                and i.group_id is not None
                and i.group_id == model_instance.group_id
            ]
            if not mod.is_group_forming(model, group):
                return await original_try(
                    self, session, model, model_instance, workers, model_instances
                )
            model_name, trigger = model.name, model_instance.name
            gpu = [i for i in group if not mod.role_takes_no_accelerator(model, i.role)]
            states = collections.Counter(getattr(i.state, "value", i.state) for i in gpu)
            if "gate" in MODES and states.get(mod.ModelInstanceStateEnum.PENDING.value):
                log.info(
                    "pdrepro gate: model %s trigger %s deferred, GPU member states %s",
                    model_name,
                    trigger,
                    dict(states),
                )
                return True
            before, start = snapshot(), time.monotonic()
            try:
                return await original_try(
                    self, session, model, model_instance, workers, model_instances
                )
            finally:
                if "probe" in MODES:
                    after = snapshot()
                    log.info(
                        "pdrepro group solve: model %s trigger %s GPU member states %s "
                        "took %.1fs; pretrained-config reads %d (uncached %d, %.1fs)",
                        model_name,
                        trigger,
                        dict(states),
                        time.monotonic() - start,
                        after["reads"] - before["reads"],
                        after["misses"] - before["misses"],
                        after["seconds"] - before["seconds"],
                    )

        cls._try_schedule_group = try_schedule_group

    def patch_routes(mod):
        original_persist = mod._persist_instance_update

        async def persist_instance_update(session, instance, source):
            if "probe" not in MODES or isinstance(source, dict):
                return await original_persist(session, instance, source)
            try:
                before = (
                    instance.worker_id, instance.worker_name, list(instance.gpu_indexes or [])
                )
                after = (source.worker_id, source.worker_name, list(source.gpu_indexes or []))
                state = (
                    getattr(instance.state, "value", instance.state),
                    getattr(source.state, "value", source.state),
                )
                label = (instance.model_name, instance.name)
            except Exception:  # diagnostics must never break the API
                before = after = None
            result = await original_persist(session, instance, source)
            if before is not None and before[0] != after[0]:
                log.info(
                    "pdrepro rebind: model %s instance %s (%s->%s) moved by a full PUT from "
                    "%s gpu %s back to %s gpu %s",
                    label[0], label[1], state[0], state[1],
                    before[1], before[2], after[1], after[2],
                )
            return result

        mod._persist_instance_update = persist_instance_update

    hooks = {
        "gpustack.scheduler.calculator": patch_calculator,
        "gpustack.scheduler.scheduler": patch_scheduler,
        "gpustack.routes.model_instances": patch_routes,
    }

    class Finder:
        """Runs a patch right after its module executes, before anyone imports from it."""

        @staticmethod
        def find_spec(name, path=None, target=None):
            hook = hooks.get(name)
            if hook is None:
                return None
            spec = importlib.machinery.PathFinder.find_spec(name, path)
            if spec is None or spec.loader is None:
                return spec
            exec_module = spec.loader.exec_module

            def run(module):
                exec_module(module)
                hook(module)

            spec.loader.exec_module = run
            return spec

    sys.meta_path.insert(0, Finder())


if MODES:
    _install()
