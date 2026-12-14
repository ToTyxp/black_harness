"""The WorktreeOccPort implementation and scope of each OCC lock."""

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed, wait
from dataclasses import asdict
from pathlib import Path
from time import monotonic
from typing import Optional, Tuple
from uuid import uuid4

from contracts.guard_contract import BranchWorktreeStatus
from contracts.worktree_contract import (
    DEFAULT_BATCH_MAX_ATTEMPTS, BranchContract, BranchInstanceSnapshot, BranchReviewRecord, GitFenceCallable,
    WorkerEvents, WorkerTurnCallable,
)
from vocab import BbxError, parse_run_id, parse_slice_id

from . import _clones as clones, _delivery as delivery, _git as g, _merge, _review, _verify
from . import _budget, _candidate_tree, _jj_backend as jj
from . import _lease_state as leases
from ._leases import LeaseKernel
from ._rounds import RoundRequest, SliceRounds
from ._spec import (
    _bind_spec, _covers_protection, _manifest, _patched_spec, _work_slices, item_for, latest, missing_spec,
    require_open, slice_base, spec_fields, staged_round,
)
from ._state import read_json
from ._status import _compact_work_result, _repository_status
from .hooks.rules import fold, scope_patterns


_HEAD_START_SEC = 1.5


def _ids(run_id, slice_id):
    return parse_run_id(run_id, phase="worktree"), parse_slice_id(slice_id, phase="worktree")


class WorktreeOccEngine(LeaseKernel):
    def __init__(
        self, worker_turn: WorkerTurnCallable, git_fence: Optional[GitFenceCallable] = None,
        hooks_dir: Optional[Path] = None, *, worker_events: WorkerEvents | None = None,
    ):
        self._rounds = SliceRounds(worker_turn, git_fence, worker_events, self.bind_lease)
        self._fence = git_fence

    check_budget = staticmethod(_budget.check_budget)

    def work(self, repo: Path, *, branch: str, goal: str = "", slices, run_id=None, model=None, effort=None,
             max_attempts=DEFAULT_BATCH_MAX_ATTEMPTS, default_verify_cmd=None,
             agy_session_dir=None):
        initialized = self.batch_init(repo, branch=branch, goal=goal, run_id=run_id,
                                      slices=_work_slices(slices, default_verify_cmd, agy_session_dir))
        run_id, run = initialized["run_id"], initialized["run"]
        if run["pending_landing"] is not None:
            self.land_batch(repo, run_id, handoff=True)
            run = self.status(repo, run_id)["run"]
        planned = run["planned_slices"]
        remaining = [sid for sid in planned if not run["slices"][sid]["staged_oid"]]
        batch = self._run_batch(repo, run_id, remaining, model=model, effort=effort,
                                max_attempts=max_attempts, work_items=run["slices"],
                                max_parallel=run["branch_contract"]["max_parallel"])
        results = {row["slice_id"]: row for row in batch.pop("results")}
        for sid in planned:
            if sid not in results:
                item = run["slices"][sid]
                attempt = staged_round(item)
                results[sid] = {**attempt, "ok": True, "run_id": run_id, "slice_id": sid, "staged": True,
                                "staged_oid": item["staged_oid"], "staged_ref": g.staged_ref(run_id, sid),
                                "reused_staged": True}
        run = self.status(repo, run_id)["run"]
        base_sha, target_ref = run["base_sha"], run["target_ref"]
        receipt = {**batch, "workspace_timings": {sid: run["slices"][sid]["workspace_timing"] for sid in planned},
                   "ok": False, "child_wt": run["child_wt"],
                   "branch": target_ref.removeprefix("refs/heads/"), "target_ref": target_ref,
                   "base_sha": base_sha, "results": [_compact_work_result(results[sid]) for sid in planned]}
        failed = [sid for sid in planned if not run["slices"][sid]["staged_oid"]]
        if failed:
            receipt["failed_slices"] = failed
            if len(failed) == len(planned):
                return receipt
        try:
            landed = self.land_batch(repo, run_id, handoff=True)
        except BbxError as exc:
            return {**receipt, "phase": exc.phase, "code": exc.code, "reason": exc.code, "error": str(exc)}
        if not landed["advanced"] or landed.get("partial") or landed.get("conflicted_slices"):
            return {**receipt, "handoff": landed}
        head_sha = landed["landed_oid"]
        assumptions = []
        for sid in planned:
            item = run["slices"][sid]
            worker = next((row["turn"] for row in reversed(item["rounds"])
                           if row.get("pinned_oid") == item["staged_oid"] and row.get("dispatch_kind") != "reverify"
                           and row.get("turn", {}).get("worker_state") == "completed" and row["turn"]["ok"]), {})
            assumptions.extend(worker.get("assumptions", ()))
        return {**receipt, "ok": True, "head_sha": head_sha, "landed_oid": head_sha, "land": landed,
                "assumptions": assumptions, **delivery.diff_summary(repo, base_sha, head_sha)}

    def branch_configure(self, repo: Path, branch: str, contract: BranchContract, *, reset: bool = False,
                         base_specified: bool | None = None, coordinator: str | None = None):
        repo, state = g.repository(repo)
        return delivery.branch_configure(repo, state, delivery.child_ref(branch), contract,
                                         reset=reset, base_specified=base_specified, coordinator=coordinator)

    def active_branch(self, repo: Path, branch: str):
        repo, state = g.repository(repo)
        return delivery.active_branch(repo, state, delivery.child_ref(branch))

    def verified_delivery(self, repo: Path, snapshot: BranchInstanceSnapshot, verified_sha: str) -> BranchReviewRecord:
        repo, state = g.repository(repo)
        return _merge.verified_delivery(repo, state, snapshot, verified_sha)

    def open_branch_review(self, repo: Path, branch: str):
        repo, state = g.repository(repo)
        return _review.open_branch_review(repo, state, delivery.child_ref(branch))

    def verify_checkout(self, checkout: Path, command: str) -> dict:
        return _verify.verify_checkout(checkout, command)

    def commit_branch_review(self, repo: Path, review, report, *, out=None, agy_session_dir=None,
                             validate_output=None, gate_only_refresh: bool = False,
                             frozen_objective_reviewed: bool = False, plan_sha256: str | None = None):
        repo, state = g.repository(repo)
        return _review.commit_branch_review(repo, state, review, report, out=out, agy_session_dir=agy_session_dir,
                                             validate_output=validate_output, gate_only_refresh=gate_only_refresh,
                                             frozen_objective_reviewed=frozen_objective_reviewed,
                                             plan_sha256=plan_sha256)

    def batch_init(self, repo: Path, *, branch: str, goal: str = "", slices, run_id=None):
        repo, state = g.repository(repo)
        run_id = parse_run_id(uuid4().hex if run_id is None else run_id, phase="batch-init")
        target = delivery.child_ref(branch)
        manifest = _manifest(repo, slices, run_id)
        jj.require_version()
        with delivery.branch_policy(repo, state, target, run_id=run_id):
            run = state.run(run_id, required=False)
            if run is None:
                run = self._init_run(repo, state, run_id, target, goal, manifest)
            elif "request" in run:
                raise BbxError("lease", "LEASE_REQUIRED", run_id)
            elif (run["target_ref"], run.get("requested_goal", run["goal"]),
                  {sid: spec_fields(value) for sid, value in run["manifest"].items()}, run["planned_slices"]) != (
                target, goal, manifest, list(manifest)
            ):
                raise BbxError("batch-init", "RUN_MANIFEST_CONFLICT", run_id)
            elif run["landed"] is None and delivery.instance(state, target) != run["instance_id"]:
                raise BbxError("batch-init", "BRANCH_INSTANCE_MISMATCH", target)
            if all(item["ready"] for item in run["slices"].values()):
                return {"run_id": run_id, "run": run}

        def create_worker(sid):
            item = run["slices"][sid]
            if item["ready"]:
                return
            jj.create_worker(repo, state, run, item, self._fence)

        if len(manifest) == 1:
            create_worker(next(iter(manifest)))
        else:
            with ThreadPoolExecutor(max_workers=len(manifest)) as pool:
                for future in as_completed(pool.submit(create_worker, sid) for sid in manifest):
                    future.result()
        return {"run_id": run_id, "run": state.run(run_id)}

    def _init_run(self, repo, state, run_id, target, goal, manifest, *, persist=True):
        if any(other["run_id"].casefold() == run_id.casefold() for other in state.records("runs")):
            raise BbxError("batch-init", "RUN_ID_CASE_CONFLICT", run_id)
        child_wt, _, base, snapshot = delivery.child(repo, state, target)
        if snapshot.merged_verified_sha:
            raise BbxError("batch-init", "BRANCH_INSTANCE_SEALED", target)
        run = {
            "run_id": run_id, "target_ref": target, "goal": snapshot.contract.goal or goal,
            "requested_goal": goal, "base_sha": base, "instance_id": snapshot.instance_id,
            "contract_version": snapshot.contract_version, "branch_contract": asdict(snapshot.contract),
            "child_wt": child_wt, "planned_slices": list(manifest), "manifest": manifest, "slices": {},
            "pending_landing": None, "landed": None, "partial_landed": None,
        }
        if snapshot.reviews:
            last = snapshot.reviews[-1]
            if last.contract_version == snapshot.contract_version and last.verdict == "ISSUES_FOUND":
                run["prior_review"] = last.out_path
        for sid, value in manifest.items():
            run["slices"][sid] = {
                "slice_id": sid, "spec": _bind_spec(value, run), "spec_version": 1,
                "base_sha": base, "head_sha": base, "ready": False,
                "wt_real": str(jj.worker_path(state, run_id, sid)), "rounds": [], "session_id": None,
                "pending_stage": None, "staged_oid": None, "staged_round_id": None, "pending_recast": None,
                "pending_rebase": None, "generation": 1, "attempts_used": 0,
            }
        if persist:
            state.save_run(run)
        return run

    def run_slice(self, repo: Path, run_id: str, slice_id: str, *, model=None, effort=None, auto_stage=False,
                  continue_turn=False, note="", findings=None, expect_round=None, max_attempts=1,
                  fresh_session=False, rebase_target=False):
        run_id, slice_id = _ids(run_id, slice_id)
        repo, state = g.repository(repo)
        return self._rounds.run(RoundRequest(
            repo, state, run_id, slice_id, model=model, effort=effort, auto_stage=auto_stage,
            continuation=continue_turn, expect_round=expect_round, note=note, findings=findings,
            max_attempts=max_attempts, fresh_session=fresh_session, rebase_target=rebase_target,
        ))

    def _run_batch(self, repo, run_id, planned, *, model, effort, max_attempts, work_items, max_parallel):
        start = monotonic()
        pending_stage = [sid for sid in planned if work_items[sid].get("pending_stage")]
        repo, state = g.repository(repo)

        def dispatch(sid, *, recover_stage=False):
            started = monotonic()
            try:
                if recover_stage:
                    receipt = self.reverify_slice(repo, run_id, sid, auto_stage=True,
                                                  expect_round=len(work_items[sid]["rounds"]))
                else:
                    receipt = self._rounds.run(RoundRequest(
                        repo, state, run_id, sid, model=model, effort=effort, auto_stage=True,
                        expect_round=len(work_items[sid]["rounds"]) or None, max_attempts=max_attempts, work_retry=True,
                    ))
            except BbxError as exc:
                receipt = {**exc.to_payload(), "run_id": run_id, "slice_id": sid, "reason": exc.code}
            return receipt, monotonic() - started

        wakeups = 0
        outcome = {sid: dispatch(sid, recover_stage=True) for sid in pending_stage}
        workers = [sid for sid in planned if sid not in outcome]
        if workers:
            with ThreadPoolExecutor(max_workers=min(len(workers), max_parallel or len(workers))) as pool:
                futures = {pool.submit(dispatch, workers[0]): workers[0]}
                if len(workers) > 1:
                    wait(futures, timeout=_HEAD_START_SEC)
                    wakeups += 1
                # An elapsed head start does not release a sibling's write scope.
                scopes = {sid: work_items[sid]["spec"]["scope"]["allowed"] for sid in workers}
                for sid in workers[1:]:
                    conflicts = [future for future, owner in futures.items() if not future.done()
                                 and any(leases.patterns_overlap(a, b) for a in scopes[sid] for b in scopes[owner])]
                    if conflicts:
                        wait(conflicts)
                    futures[pool.submit(dispatch, sid)] = sid
                for future in as_completed(futures):
                    outcome[futures[future]] = future.result()
                    wakeups += 1
        results = [outcome[sid][0] for sid in planned]
        durations = [outcome[sid][1] for sid in planned]
        wall = monotonic() - start
        wall_ms = max(0, round(wall * 1000))
        crit_ms = max(0, round(max(durations, default=0) * 1000))
        speedup = round(max(0.0, sum(durations)) / wall, 3) if durations and wall_ms > 0 and wall > 0 else 1.0
        breakers = [result for result in results if
                    "loop_breaker" in result.get("reason", "").lower()
                    or result.get("turn", {}).get("metrics", {}).get("loop_breaker")
                    or result.get("turn", {}).get("metrics", {}).get("loop_breakers_tripped")]
        return {"ok": all(result["ok"] for result in results), "run_id": run_id, "results": results,
                "batch_wall_ms": wall_ms, "critical_path_ms": crit_ms,
                "parallel_speedup_ratio": speedup, "coordinator_wakeups": wakeups,
                "auto_healed_slices": sum(bool(result.get("auto_healed") and result["ok"]) for result in results),
                "loop_breakers_tripped": len(breakers)}

    def reverify_slice(self, repo: Path, run_id: str, slice_id: str, *, auto_stage=False, expect_round=None, note=""):
        run_id, slice_id = _ids(run_id, slice_id)
        repo, state = g.repository(repo)
        return self._rounds.run(RoundRequest(
            repo, state, run_id, slice_id, auto_stage=auto_stage, reverify=True, expect_round=expect_round, note=note,
        ))

    def update_spec(self, repo: Path, run_id: str, slice_id: str, *, patch):
        run_id, slice_id = _ids(run_id, slice_id)
        if not isinstance(patch, Mapping):
            raise BbxError("spec", "INVALID_SPEC_PATCH", "Expected a specification patch object")
        _, state = g.repository(repo)
        with state.slice_transaction(run_id, slice_id):
            run = state.run(run_id)
            item = run["slices"].get(slice_id)
            if item and "reservation" in item and not item.get("claimed"):
                row = item["lease"]
                if leases.projected(row).state != "ACTIVE" or not patch or patch.keys() - {"scope"}:
                    raise BbxError("lease", "LEASE_REQUIRED", slice_id)
                leases.require_owner(run, item, row["lease_id"])
            else:
                item = item_for(run, slice_id)
                leases.prepare_manual(run, item)
                row = None
            require_open(run, item)
            value = _patched_spec(item, run, patch)
            if value["scope"] != item["spec"]["scope"]:
                allowed = value["scope"]["allowed"]
                leases.require_available(state, run, allowed, exclude=row["lease_id"] if row else None)
                if row:
                    if not allowed:
                        raise BbxError("spec", "SPEC_INCOMPLETE", "scope")
                    row["write_scope"] = allowed
            snapshot = delivery.load_branch_snapshot(state, run["target_ref"])
            if snapshot is not None and snapshot.instance_id == run["instance_id"]:
                required = set(map(fold, snapshot.contract.protect))
                if not _covers_protection(value, required):
                    raise BbxError("spec", "BRANCH_PROTECTION_REQUIRED",
                                   "The updated scope must include the current branch protection.")
            if value != item["spec"]:
                item.update(spec=value, spec_version=item["spec_version"] + 1)
                state.save_run(run)
            return {"run_id": run_id, "slice_id": slice_id, "spec_version": item["spec_version"], "spec": value,
                    "missing": missing_spec(value)}

    def recast_slice(self, repo: Path, run_id: str, slice_id: str, *, reason=""):
        run_id, slice_id = _ids(run_id, slice_id)
        repo, state = g.repository(repo)
        with state.slice_transaction(run_id, slice_id):
            run = state.run(run_id)
            item = item_for(run, slice_id)
            _budget.require_idle(item)
            leases.prepare_manual(run, item)
            pending = item["pending_recast"]
            wt = jj.validate_worker_directory(state, run, item)
            if item["slice_id"] != slice_id:
                raise BbxError("recast", "WORKER_PATH_DENY", str(wt))
            base = slice_base(run, item)
            if not pending:
                require_open(run, item)
                archive = str(wt.parent / f".recast-{uuid4().hex}") if wt.exists() else None
                imported = g.ref_oid(repo, g.imported_ref(run_id, slice_id))
                pending = {"archive": archive, "reason": reason, "previous_head_sha": item["head_sha"],
                           "previous_head_source": "imported_ref" if imported == item["head_sha"] else "ledger"}
                try:
                    jj.inspect_worker(state, run, item, self._fence)
                except BbxError as exc:
                    pending["damaged_reason"] = exc.code
                item["pending_recast"] = pending
                state.save_run(run)
            replacement = jj.rebuild(repo, state, run, item, pending, self._fence)
            previous = latest(item)
            if previous and previous["state"] == "started":
                previous.update(state="finished", ok=False, reason="SLICE_RECAST")
            item.update(pending_recast=None, head_sha=base, session_id=None, **replacement,
                        recast_after_round_id=previous["round_id"] if previous else None)
            item.setdefault("recasts", []).append(pending)
            state.save_run(run)
            return {"run_id": run_id, "slice_id": slice_id, "head_sha": base, **pending}

    def land_batch(self, repo: Path, run_id: str, *, handoff=False):
        run_id = parse_run_id(run_id, phase="land")
        repo, state = g.repository(repo)
        return {"run_id": run_id, **delivery.land(repo, state, run_id, handoff=handoff)}

    def merge_main(self, repo: Path, branch: str, verified_sha: str, *, cleanup=False, confirm=None):
        repo, state = g.repository(repo)
        return _merge.merge(repo, state, branch, verified_sha, cleanup=cleanup, confirm=confirm)

    def merge_branch(self, repo: Path, branch: str, verified_sha: str, *, cleanup=False):
        repo, state = g.repository(repo)
        return _merge.merge_branch(repo, state, branch, verified_sha, cleanup=cleanup)

    def status(self, repo: Path, run_id=None, slice_id=None):
        repo, state = g.repository(repo)
        if run_id is None:
            if slice_id is not None:
                raise BbxError("status", "RUN_REQUIRED", "A slice ID requires a run ID")
            return _repository_status(repo, state)
        run = state.run(parse_run_id(run_id, phase="status"))
        if slice_id is not None:
            slice_id = parse_slice_id(slice_id, phase="status")
            run["slices"] = {slice_id: item_for(run, slice_id)}
        return {"run": run}

    def resolve_child_worktree(self, repo: Path, branch: str) -> Optional[BranchWorktreeStatus]:
        try:
            repo, state = g.repository(repo)
            target = delivery.child_ref(branch)
            expected = delivery.child_path(state, target)
            snapshot = delivery.load_branch_snapshot(state, target)
            registered = snapshot is not None and delivery.registered_child(repo, state, target) is not None
            return BranchWorktreeStatus(child_wt=expected, registered=registered,
                                        protect=snapshot.contract.protect if snapshot else (),
                                        base_ref=snapshot.contract.base_ref if snapshot else g.MAIN_REF)
        except (BbxError, KeyError, OSError, RuntimeError, StopIteration, TypeError, ValueError):
            return None

    def run_matches_branch(
        self, repo: Path, run_id: str, branch: str, required_protect: Tuple[str, ...] = (),
        *, slice_patch=None,
    ) -> bool:
        try:
            run_id = parse_run_id(run_id, phase="worktree")
            _, state = g.repository(repo)
            target = delivery.child_ref(branch)
            identity = delivery.instance(state, target)
            run = state.run(run_id)
            if identity is None or identity != run.get("instance_id") or run.get("target_ref") != target:
                return False
            required = set(map(fold, scope_patterns(required_protect)))
            if slice_patch is not None:
                sid, patch = slice_patch
                item = run["slices"][sid]
                if not item["ready"] and "reservation" not in item:
                    return False
                value = _patched_spec(item, run, patch)
                return _covers_protection(value, required)
            if required:
                slices = run["slices"]
                if not isinstance(slices, Mapping) or not slices:
                    return False
                for item in slices.values():
                    specs = [item["spec"]]
                    if item["staged_oid"]:
                        staged = staged_round(item)
                        specs.append(staged["spec"])
                    for value in specs:
                        if not _covers_protection(value, required):
                            return False
            return True
        except (BbxError, KeyError, OSError, RuntimeError, StopIteration, TypeError, ValueError):
            return False

    def gc(self, repo: Path, *, apply=False):
        repo, state = g.repository(repo)
        inventory = {"clones": [], "refs": [], "branches": [], "removed_clones": [], "removed_refs": [],
                     "removed_branches": [], "graphs": [], "removed_graphs": []}
        instances = {}
        receipts = {}
        for snapshot in state.records("runs"):
            identity = snapshot["instance_id"]
            instances.setdefault(identity, []).append(snapshot)
            run_id = snapshot["run_id"]
            for sid in snapshot["planned_slices"]:
                try:
                    with state.slice_transaction(run_id, sid):
                        run = state.run(run_id)
                        main = g.ref_oid(repo, g.MAIN_REF)
                        merge = next((row for row in state.records("merges")
                                      if row["target_ref"] == run["target_ref"]
                                      and row["instance_id"] == run["instance_id"]
                                      and run_id in row["run_ids"] and main
                                      and g.ancestor(repo, row["verified_sha"], main)), None)
                        cleared = self._collect(repo, state, run, sid, merge, inventory, apply=apply)
                        # One retained or busy slice vetoes collection for the entire instance.
                        checked = receipts.setdefault(identity, merge)
                        if not cleared or run != snapshot or checked != merge:
                            receipts[identity] = None
                except (OSError, ValueError, BbxError) as exc:
                    receipts[identity] = None
                    inventory.setdefault("warnings", []).append({"slice_id": sid, "detail": str(exc)})
        if instances:
            self._collect_graphs(repo, state, instances, receipts, inventory, apply=apply)
        delivery.collect_branch_snapshots(repo, state, inventory, apply=apply)
        return inventory

    def _collect_graphs(self, repo, state, instances, receipts, inventory, *, apply):
        # All runs of an instance share one graph. Recheck after releasing the slice and run locks.
        with state.policy_lock():
            current = {}
            for run in state.records("runs"):
                current.setdefault(run["instance_id"], []).append(run)
            merges = {row["instance_id"]: row for row in state.records("merges")}
            pending = {row["instance_id"] for path in state.subdir("merges").glob(".*.pending")
                       if (row := read_json(path))}
            main = g.ref_oid(repo, g.MAIN_REF)
            for identity, runs in instances.items():
                try:
                    merge = receipts.get(identity)
                    eligible = (merge is not None and merges.get(identity) == merge and identity not in pending
                                and current.get(identity) == runs and main is not None
                                and g.ancestor(repo, merge["verified_sha"], main))
                    jj.collect_graph(state, runs, self._fence, inventory, eligible=eligible, apply=apply)
                except (OSError, ValueError, BbxError) as exc:
                    inventory.setdefault("warnings", []).append({"instance_id": identity, "detail": str(exc)})

    def _collect(self, repo, state, run, sid, merge, inventory, *, apply):
        run_id = run["run_id"]
        item = run["slices"][sid]
        wt = Path(item["wt_real"])
        disposition = None
        if merge:
            if "slice_dispositions" in merge:
                disposition = merge["slice_dispositions"].get(run_id, {}).get(sid)
            elif run["landed"] and sid in run["landed"]["slice_heads"]:
                disposition = "engine_landed"
        disposed = disposition in ("engine_landed", "coordinator_resolved")
        stable = (item["ready"] and not run["pending_landing"] and (latest(item) or {}).get("state") != "started"
                  and not any(item.get(key) for key in ("pending_stage", "pending_rebase", "pending_recast")))
        reclaimable = disposed and stable
        if wt.is_dir() or wt.is_symlink():
            reclaimable = reclaimable and _candidate_tree.reclaimable(
                repo, jj.inspect_worker(state, run, item, self._fence), item,
            )
            inventory["clones"].append({"wt_real": str(wt), "reclaimable": reclaimable})
            if apply and reclaimable:
                jj.remove_worker(state, run, item, self._fence)
                inventory["removed_clones"].append(str(wt))
        refs = [(g.staged_ref(run_id, sid), item["staged_oid"], disposed and stable),
                (g.imported_ref(run_id, sid), item["head_sha"], disposed and stable)]
        if sid == run["planned_slices"][0]:
            refs.append((delivery.prepared_ref(run), delivery.prepared_oid(run),
                         bool(merge) and not run["pending_landing"]))
        for ref, oid, eligible in refs:
            if current := g.ref_oid(repo, ref):
                remove_ref = eligible and current == oid
                inventory["refs"].append({"ref": ref, "oid": current, "reclaimable": remove_ref})
                if apply and remove_ref:
                    g.git(repo, "update-ref", "--no-deref", "-d", ref, current)
                    inventory["removed_refs"].append(ref)
        return reclaimable and run.get("merged_verified_sha") == merge["verified_sha"]

    def create_cow_sandbox(self, repo: Path):
        return clones.cow_sandbox(repo)
