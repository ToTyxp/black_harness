"""The WorktreeOccPort implementation and scope of each OCC lock."""

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed, wait
from dataclasses import asdict
from heapq import nlargest
from math import isfinite
from pathlib import Path
from time import monotonic
from typing import Optional, Tuple
from uuid import uuid4

from contracts.guard_contract import BranchWorktreeStatus
from contracts.worktree_contract import (
    DEFAULT_HEAD_START_SEC, STATUS_GOAL_PREVIEW_CHARS, STATUS_RUNS_LIMIT, STATUS_SLICE_PREVIEW_LIMIT,
    WORK_VERIFY_PASS_TAIL_CHARS, BranchContract, ChildWorktreeInfo, GitFenceCallable, SliceSpec, WorkerTurnCallable,
)
from vocab import BbxError, parse_run_id, parse_slice_id

from . import _clones as clones, _delivery as delivery, _git as g, _verify
from ._rounds import SliceRounds, item_for, latest, missing_spec, require_open, slice_base, spec
from ._state import directory, sync_directory
from .hooks.rules import fold, scope_patterns


def _ids(run_id, slice_id):
    return parse_run_id(run_id, phase="worktree"), parse_slice_id(slice_id, phase="worktree")


def _slice_input(raw):
    if not isinstance(raw, Mapping):
        raise BbxError("batch-init", "INVALID_SLICE", "Expected a slice object")
    sid = parse_slice_id(raw.get("slice_id"), phase="batch-init")
    flat = {key: value for key, value in raw.items() if key != "slice_id"}
    if "spec" in flat and len(flat) != 1:
        raise BbxError("batch-init", "AMBIGUOUS_SPEC", sid)
    return sid, flat.get("spec", flat)


def _manifest(repo, slices, run_id):
    manifest = {}
    seen = set()
    for raw in slices:
        sid, value = _slice_input(raw)
        if sid.casefold() in seen:
            raise BbxError("batch-init", "DUPLICATE_SLICE", sid)
        g.git(repo, "check-ref-format", f"refs/heads/work/{run_id}/{sid}")
        manifest[sid] = spec(value)
        seen.add(sid.casefold())
    if not manifest:
        raise BbxError("batch-init", "INVALID_SLICES", "Expected at least one slice")
    return manifest


def _work_slices(slices, default_verify_cmd, agy_session_dir):
    normalized = []
    for raw in slices:
        sid, value = _slice_input(raw)
        if isinstance(value, SliceSpec):
            value = asdict(value)
        if isinstance(value, Mapping):
            value = dict(value)
            for key, default in (("verify_cmd", default_verify_cmd), ("agy_session_dir", agy_session_dir)):
                current = value.get(key)
                if default is not None and (current is None or isinstance(current, str) and not current.strip()):
                    value[key] = default
            if agy_session_dir and value.get("agy_session_dir") != agy_session_dir:
                raise BbxError("spec", "BAD_SLICE_SPEC", f"Slice {sid} cannot override the batch agy_session_dir")
        normalized.append({"slice_id": sid, "spec": value})
    return normalized


def _bind_spec(value, run):
    if "contract_version" not in run:
        return value
    contract = run["branch_contract"]
    value = {**value, "instance_id": run["instance_id"], "contract_version": run["contract_version"]}
    if contract["plan"] or contract["goal"]:
        value.pop("plan", None)
        value.pop("goal", None)
        if contract["plan"]:
            value["plan"] = contract["plan"]
        else:
            value["goal"] = contract["goal"]
    if contract["agy_session_dir"]:
        value["agy_session_dir"] = contract["agy_session_dir"]
    if run.get("prior_review"):
        value["prior_review"] = run["prior_review"]
    scope = value["scope"]
    value["scope"] = {**scope, "protected": list(dict.fromkeys([*scope["protected"], *contract["protect"]]))}
    return value


def _patched_spec(item, run, patch):
    return _bind_spec(spec({**item["spec"], **patch}), run)


def _covers_protection(value, required):
    return required.issubset(map(fold, scope_patterns(value["scope"]["protected"])))


def _trim_verify_output(tail, limit):
    if len(tail) <= limit:
        return tail
    prefix = "...(truncated)\n"
    if limit <= len(prefix):
        return prefix[:limit]
    return prefix + tail[-(limit - len(prefix)):]


def _compact_work_result(row):
    result = {key: value for key, value in row.items() if key != "spec"}
    verify = result.get("verify")
    if result.get("ok") is True and isinstance(verify, dict) and verify.get("ok") is True:
        result.pop("findings", None)
        if isinstance(tail := verify.get("output_tail"), str):
            result["verify"] = {**verify, "output_tail": _trim_verify_output(tail, WORK_VERIFY_PASS_TAIL_CHARS)}
    return result


def _is_live_run(run, current_instance):
    return (not run.get("merged_verified_sha") and current_instance is not None
            and run.get("instance_id") == current_instance)


def _run_state(run, current_instance):
    if run.get("merged_verified_sha"):
        return "merged"
    if not _is_live_run(run, current_instance):
        return "stale"
    if run.get("landed"):
        return "landed"
    if run.get("partial_landed"):
        return "partial"
    return "active"


def _repository_status(repo, state):
    instances = {}
    total_runs = total_merges = 0

    def run_summaries():
        nonlocal total_runs
        for mtime_ns, run in state.iter_records_with_mtime("runs"):
            total_runs += 1
            run_id, target = run["run_id"], run["target_ref"]
            if not run.get("merged_verified_sha") and target not in instances:
                instances[target] = delivery.instance(state, target)
            current_instance = instances.get(target)
            planned = run["planned_slices"]
            landed = run.get("landed") or run.get("partial_landed") or {}
            yield (_is_live_run(run, current_instance), mtime_ns, run_id), {
                "run_id": run_id, "target_ref": target, "branch": target.removeprefix("refs/heads/"),
                "child_wt": run["child_wt"], "base_sha": run["base_sha"],
                "goal": run["goal"][:STATUS_GOAL_PREVIEW_CHARS], "state": _run_state(run, current_instance),
                "planned_slices": planned[:STATUS_SLICE_PREVIEW_LIMIT], "total_slices": len(planned),
                "staged_slices": sum(bool(item.get("staged_oid")) for item in run["slices"].values()),
                "landed_oid": landed.get("landed_oid"), "merged_verified_sha": run.get("merged_verified_sha"),
            }

    def merge_summaries():
        nonlocal total_merges
        for mtime_ns, row in state.iter_records_with_mtime("merges"):
            total_merges += 1
            rank = str(row.get("merged_at") or ""), mtime_ns, str(row.get("verified_sha") or "")
            yield rank, {
                "verified_sha": row.get("verified_sha"), "target_ref": row.get("target_ref"),
                "main_after": row.get("main_after"), "merged_at": row.get("merged_at"),
                "runs": row.get("run_ids", row.get("runs", []))[:STATUS_SLICE_PREVIEW_LIMIT],
            }

    runs = [row for _, row in nlargest(STATUS_RUNS_LIMIT, run_summaries(), key=lambda entry: entry[0])]
    merges = [row for _, row in nlargest(STATUS_RUNS_LIMIT, merge_summaries(), key=lambda entry: entry[0])]
    branches = []
    main = g.ref_oid(repo, g.MAIN_REF)
    for snapshot in delivery.branch_snapshots(state):
        target = snapshot.target_ref
        if snapshot.merged_verified_sha or (head := g.ref_oid(repo, target)) is None:
            continue
        contract = snapshot.contract
        branches.append({
            "branch": target.removeprefix("refs/heads/"), "target_ref": target,
            "instance_id": snapshot.instance_id, "contract_version": snapshot.contract_version,
            "head_sha": head, "main_base_sha": main, "configured": contract.configured,
            "plan": contract.plan, "goal": contract.goal, "gate": contract.gate, "protect": list(contract.protect),
            "review_status": delivery.review_status(repo, snapshot, head, main),
            "latest_review": asdict(snapshot.reviews[-1]) if snapshot.reviews else None,
        })
    return {"runs": runs, "total_runs": total_runs, "merges": merges, "total_merges": total_merges,
            "branches": branches}


class WorktreeOccEngine:
    def __init__(
        self, worker_turn: WorkerTurnCallable, git_fence: Optional[GitFenceCallable] = None,
        hooks_dir: Optional[Path] = None,
    ):
        hooks = Path(hooks_dir if hooks_dir is not None else Path(__file__).parent / "hooks").resolve()
        self._rounds = SliceRounds(worker_turn, git_fence)
        self._fence = git_fence
        self._hooks = hooks

    def work(self, repo: Path, *, branch: str, goal: str = "", slices, run_id=None, model=None, effort=None,
             max_attempts=2, head_start_sec=DEFAULT_HEAD_START_SEC, default_verify_cmd=None,
             agy_session_dir=None):
        initialized = self.batch_init(repo, branch=branch, goal=goal, run_id=run_id,
                                      slices=_work_slices(slices, default_verify_cmd, agy_session_dir))
        run_id, run = initialized["run_id"], initialized["run"]
        if run["pending_landing"] is not None:
            self.land_batch(repo, run_id, handoff=True)
            run = self.status(repo, run_id)["run"]
        planned = run["planned_slices"]
        remaining = [sid for sid in planned if not run["slices"][sid]["staged_oid"]]
        batch = self._run_batch(repo, run_id, remaining, model=model, effort=effort, auto_stage=True,
                                max_attempts=max_attempts, head_start_sec=head_start_sec, work_items=run["slices"])
        results = {row["slice_id"]: row for row in batch.pop("results")}
        for sid in planned:
            if sid not in results:
                item = run["slices"][sid]
                attempt = next(row for row in item["rounds"] if row["round_id"] == item["staged_round_id"])
                results[sid] = {**attempt, "ok": True, "run_id": run_id, "slice_id": sid, "staged": True,
                                "staged_oid": item["staged_oid"], "staged_ref": g.staged_ref(run_id, sid),
                                "reused_staged": True}
        run = self.status(repo, run_id)["run"]
        base_sha, target_ref = run["base_sha"], run["target_ref"]
        receipt = {**batch, "ok": False, "child_wt": run["child_wt"],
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

    def child_create(self, repo: Path, branch: str) -> ChildWorktreeInfo:
        repo, state = g.repository(repo)
        target = delivery.child_ref(branch)
        with delivery.branch_policy(repo, state, target):
            child_wt, short, base, snapshot = delivery.child(repo, state, target)
        return ChildWorktreeInfo(child_wt, short, snapshot.target_ref, base, snapshot.instance_id)

    def branch_configure(self, repo: Path, branch: str, contract: BranchContract, *, reset=False):
        repo, state = g.repository(repo)
        return delivery.branch_configure(repo, state, delivery.child_ref(branch), contract, reset=reset)

    def open_branch_review(self, repo: Path, branch: str):
        repo, state = g.repository(repo)
        return delivery.open_branch_review(repo, state, delivery.child_ref(branch))

    def verify_checkout(self, checkout: Path, command: str) -> dict:
        return _verify.verify_checkout(checkout, command)

    def commit_branch_review(self, repo: Path, review, report, *, out=None, agy_session_dir=None,
                             validate_output=None, gate_only_refresh: bool = False,
                             frozen_objective_reviewed: bool = False, plan_sha256: str | None = None):
        repo, state = g.repository(repo)
        return delivery.commit_branch_review(repo, state, review, report, out=out, agy_session_dir=agy_session_dir,
                                             validate_output=validate_output, gate_only_refresh=gate_only_refresh,
                                             frozen_objective_reviewed=frozen_objective_reviewed,
                                             plan_sha256=plan_sha256)

    def batch_init(self, repo: Path, *, branch: str, goal: str = "", slices, run_id=None):
        repo, state = g.repository(repo)
        run_id = parse_run_id(uuid4().hex if run_id is None else run_id, phase="batch-init")
        target = delivery.child_ref(branch)
        manifest = _manifest(repo, slices, run_id)
        with delivery.branch_policy(repo, state, target, run_id=run_id):
            run = state.run(run_id, required=False)
            if run is None:
                run = self._init_run(repo, state, run_id, target, goal, manifest)
            elif (run["target_ref"], run.get("requested_goal", run["goal"]), run["manifest"], run["planned_slices"]) != (
                target, goal, manifest, list(manifest)
            ):
                raise BbxError("batch-init", "RUN_MANIFEST_CONFLICT", run_id)
            elif run["landed"] is None and delivery.instance(state, target) != run["instance_id"]:
                raise BbxError("batch-init", "BRANCH_INSTANCE_MISMATCH", target)
            if all(item["ready"] for item in run["slices"].values()):
                return {"run_id": run_id, "run": run}

        def create_worker(sid):
            with state.slice_lock(run_id, sid, blocking=True):
                run = state.run(run_id)
                item = run["slices"][sid]
                if item["ready"]:
                    return
                if delivery.instance(state, target) != run["instance_id"]:
                    raise BbxError("batch-init", "BRANCH_INSTANCE_MISMATCH", target)
                clones.create_worker(repo, Path(item["wt_real"]), slice_base(run, item),
                                     run_id, sid, self._hooks, self._fence)
                with state.run_lock(run_id):
                    run = state.run(run_id)
                    run["slices"][sid]["ready"] = True
                    state.save_run(run)

        if len(manifest) == 1:
            create_worker(next(iter(manifest)))
        else:
            with ThreadPoolExecutor(max_workers=len(manifest)) as pool:
                for future in as_completed(pool.submit(create_worker, sid) for sid in manifest):
                    future.result()
        return {"run_id": run_id, "run": state.run(run_id)}

    def _init_run(self, repo, state, run_id, target, goal, manifest):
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
                "wt_real": str(clones.worker_path(state, run_id, sid)), "rounds": [], "session_id": None,
                "pending_stage": None, "staged_oid": None, "staged_round_id": None, "pending_recast": None,
                "pending_rebase": None,
            }
        state.save_run(run)
        return run

    def run_slice(self, repo: Path, run_id: str, slice_id: str, *, model=None, effort=None, auto_stage=False,
                  continue_turn=False, note="", findings=None, expect_round=None, max_attempts=1,
                  fresh_session=False, rebase_target=False):
        run_id, slice_id = _ids(run_id, slice_id)
        repo, state = g.repository(repo)
        return self._rounds.run(repo, state, run_id, slice_id, model=model, effort=effort, auto_stage=auto_stage,
                                continuation=continue_turn, reverify=False, expect_round=expect_round,
                                note=note, findings=findings, max_attempts=max_attempts,
                                fresh_session=fresh_session, rebase_target=rebase_target)

    def run_batch(self, repo: Path, run_id: str, *, model=None, effort=None, auto_stage=False, max_attempts=2,
                  head_start_sec=DEFAULT_HEAD_START_SEC):
        run_id = parse_run_id(run_id, phase="run-batch")
        repo, state = g.repository(repo)
        planned = state.run(run_id)["planned_slices"]
        return self._run_batch(repo, run_id, planned, model=model, effort=effort, auto_stage=auto_stage,
                               max_attempts=max_attempts, head_start_sec=head_start_sec)

    def _run_batch(self, repo, run_id, planned, *, model, effort, auto_stage, max_attempts, head_start_sec,
                   work_items=None):
        start = monotonic()
        if (not isinstance(head_start_sec, (int, float)) or not isfinite(head_start_sec) or head_start_sec < 0):
            raise BbxError("run-batch", "INVALID_HEAD_START", "Expected a finite nonnegative number of seconds")
        work_items = work_items or {}
        pending_stage = [sid for sid in planned if work_items.get(sid, {}).get("pending_stage")]
        if work_items:
            repo, state = g.repository(repo)

        def dispatch(sid, *, recover_stage=False):
            started = monotonic()
            try:
                if recover_stage:
                    receipt = self.reverify_slice(repo, run_id, sid, auto_stage=True,
                                                  expect_round=len(work_items[sid]["rounds"]))
                elif work_items:
                    receipt = self._rounds.run(
                        repo, state, run_id, sid, model=model, effort=effort, auto_stage=auto_stage,
                        continuation=False, reverify=False, expect_round=len(work_items[sid]["rounds"]) or None,
                        note="", findings=None, max_attempts=max_attempts, work_retry=True,
                    )
                else:
                    receipt = self.run_slice(repo, run_id, sid, model=model, effort=effort, auto_stage=auto_stage,
                                             max_attempts=max_attempts)
            except BbxError as exc:
                receipt = {**exc.to_payload(), "run_id": run_id, "slice_id": sid, "reason": exc.code}
            return receipt, monotonic() - started

        wakeups = 0
        outcome = {sid: dispatch(sid, recover_stage=True) for sid in pending_stage}
        workers = [sid for sid in planned if sid not in outcome]
        if workers:
            with ThreadPoolExecutor(max_workers=len(workers)) as pool:
                futures = {pool.submit(dispatch, workers[0]): workers[0]}
                if len(workers) > 1 and head_start_sec:
                    wait(futures, timeout=head_start_sec)
                    wakeups += 1
                futures.update((pool.submit(dispatch, sid), sid) for sid in workers[1:])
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
        return self._rounds.run(repo, state, run_id, slice_id, model=None, effort=None, auto_stage=auto_stage,
                                continuation=False, reverify=True, expect_round=expect_round,
                                note=note, findings=None)

    def update_spec(self, repo: Path, run_id: str, slice_id: str, *, patch):
        run_id, slice_id = _ids(run_id, slice_id)
        if not isinstance(patch, Mapping):
            raise BbxError("spec", "INVALID_SPEC_PATCH", "Expected a specification patch object")
        _, state = g.repository(repo)
        with state.run_lock(run_id):
            run = state.run(run_id)
            item = item_for(run, slice_id)
            require_open(run, item)
            value = _patched_spec(item, run, patch)
            with state.policy_lock():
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

    def stage_slice(self, repo: Path, run_id: str, slice_id: str, *, cleanup=False):
        run_id, slice_id = _ids(run_id, slice_id)
        repo, state = g.repository(repo)
        with state.slice_lock(run_id, slice_id):
            return self._rounds.stage(repo, state, run_id, slice_id, cleanup=cleanup)

    def recast_slice(self, repo: Path, run_id: str, slice_id: str, *, reason=""):
        run_id, slice_id = _ids(run_id, slice_id)
        repo, state = g.repository(repo)
        with state.slice_lock(run_id, slice_id):
            with state.run_lock(run_id):
                run = state.run(run_id)
                item = item_for(run, slice_id)
                pending = item["pending_recast"]
                wt = clones.worker_path(state, run_id, slice_id)
                if str(wt) != item["wt_real"] or item["slice_id"] != slice_id:
                    raise BbxError("recast", "WORKER_PATH_DENY", str(wt))
                directory(wt.parent.parent)
                directory(wt.parent)
                directory(wt)
                base = slice_base(run, item)
                if not pending:
                    require_open(run, item)
                    archive = str(wt.parent / f".recast-{uuid4().hex}") if wt.exists() else None
                    pending = {"archive": archive, "reason": reason}
                    try:
                        clones.inspect_worker(wt, run_id, slice_id, self._fence)
                        pending.update(previous_head_sha=g.head(wt), previous_head_source="worktree")
                    except (BbxError, OSError) as exc:
                        damaged = exc.code if isinstance(exc, BbxError) else type(exc).__name__
                        if isinstance(exc, BbxError) and damaged not in {
                            "WORKER_GIT_DENY", "WORKER_GIT_CONFIG_DENY", "BAD_STATE_PATH", "GIT_FAILED",
                            "GIT_DIRECTORY_DENY",
                        }:
                            raise
                        # An imported ref can outlive a recast or precede its ledger receipt.
                        ledger_head = item["head_sha"]
                        imported = g.ref_oid(repo, g.imported_ref(run_id, slice_id))
                        pending.update(previous_head_sha=ledger_head,
                                       previous_head_source="imported_ref" if imported == ledger_head else "ledger",
                                       damaged_reason=damaged)
                    item["pending_recast"] = pending
                    state.save_run(run)
                else:
                    # Older pending records capture HEAD only after a successful inspection.
                    pending.setdefault("previous_head_source", "worktree")
                    if pending.get("damaged_reason") and pending["previous_head_sha"] != item["head_sha"]:
                        pending.update(previous_head_sha=item["head_sha"], previous_head_source="ledger")
            if pending["archive"]:
                archive = Path(pending["archive"])
                if archive.parent != wt.parent or not archive.name.startswith(".recast-"):
                    raise BbxError("recast", "WORKER_PATH_DENY", str(archive))
                if not directory(archive).exists():
                    wt.rename(archive)
                    sync_directory(wt.parent)
            clones.create_worker(repo, wt, base, run_id, slice_id, self._hooks, self._fence)
            if g.head(wt) != base:
                raise BbxError("recast", "STEP_HEAD_CONFLICT", str(wt))
            with state.run_lock(run_id):
                run = state.run(run_id)
                item = item_for(run, slice_id)
                previous = latest(item)
                if previous and previous["state"] == "started":
                    previous.update(state="finished", ok=False, reason="SLICE_RECAST")
                item.update(pending_recast=None, head_sha=base, session_id=None,
                            recast_after_round_id=previous["round_id"] if previous else None)
                item.setdefault("recasts", []).append(pending)
                state.save_run(run)
            return {"run_id": run_id, "slice_id": slice_id, "head_sha": base, **pending}

    def land_batch(self, repo: Path, run_id: str, *, cleanup=False, handoff=False):
        run_id = parse_run_id(run_id, phase="land")
        repo, state = g.repository(repo)
        result = {"run_id": run_id, **delivery.land(repo, state, run_id, handoff=handoff)}
        if cleanup:
            warnings = []
            for sid in result["slice_heads"]:
                try:
                    with state.slice_lock(run_id, sid):
                        item = state.run(run_id)["slices"][sid]
                        if warning := clones.cleanup_staged_worker(item, run_id, sid, self._fence):
                            warnings.append(warning)
                except BbxError as exc:
                    warnings.append(exc.to_payload())
            if warnings:
                result["warnings"] = warnings
        return result

    def merge_main(self, repo: Path, branch: str, verified_sha: str, *, cleanup=False):
        repo, state = g.repository(repo)
        return delivery.merge(repo, state, branch, verified_sha, cleanup=cleanup)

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
            expected = delivery._child_path(state, target)
            snapshot = delivery.load_branch_snapshot(state, target)
            registered = snapshot is not None and delivery.registered_child(repo, state, target) is not None
            return BranchWorktreeStatus(child_wt=expected, registered=registered,
                                        protect=snapshot.contract.protect if snapshot else ())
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
                value = _patched_spec(item_for(run, sid), run, patch)
                return _covers_protection(value, required)
            if required:
                slices = run["slices"]
                if not isinstance(slices, Mapping) or not slices:
                    return False
                for item in slices.values():
                    specs = [item["spec"]]
                    if item["staged_oid"]:
                        staged = next(row for row in item["rounds"] if row["round_id"] == item["staged_round_id"])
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
                     "removed_branches": []}
        for snapshot in state.records("runs"):
            run_id = snapshot["run_id"]
            for sid in snapshot["planned_slices"]:
                try:
                    with state.slice_lock(run_id, sid), state.run_lock(run_id):
                        run = state.run(run_id)
                        main = g.ref_oid(repo, g.MAIN_REF)
                        merge = next((row for row in state.records("merges")
                                      if row["target_ref"] == run["target_ref"]
                                      and row["instance_id"] == run["instance_id"]
                                      and run_id in row["run_ids"] and main
                                      and g.ancestor(repo, row["verified_sha"], main)), None)
                        self._collect(repo, run, sid, merge, inventory, apply=apply)
                except (OSError, BbxError) as exc:
                    inventory.setdefault("warnings", []).append({"slice_id": sid, "detail": str(exc)})
        delivery.collect_branch_snapshots(repo, state, inventory, apply=apply)
        return inventory

    def _collect(self, repo, run, sid, merge, inventory, *, apply):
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
        stable = not any(item.get(key) for key in ("pending_stage", "pending_rebase", "pending_recast"))
        if wt.is_dir() or wt.is_symlink():
            reclaimable = disposed and stable and clones.reclaimable(
                wt, run_id, sid, self._fence, expected=item["head_sha"],
            )
            inventory["clones"].append({"wt_real": str(wt), "reclaimable": reclaimable})
            if apply and reclaimable:
                clones.remove_worker(wt)
                inventory["removed_clones"].append(str(wt))
        refs = [(g.staged_ref(run_id, sid), item["staged_oid"], disposed and stable),
                (g.imported_ref(run_id, sid), item["head_sha"], disposed and stable)]
        if sid == run["planned_slices"][0]:
            refs.append((delivery.prepared_ref(run), delivery.prepared_oid(run),
                         bool(merge) and not run["pending_landing"]))
        for ref, oid, eligible in refs:
            if current := g.ref_oid(repo, ref):
                reclaimable = eligible and current == oid
                inventory["refs"].append({"ref": ref, "oid": current, "reclaimable": reclaimable})
                if apply and reclaimable:
                    g.git(repo, "update-ref", "--no-deref", "-d", ref, current)
                    inventory["removed_refs"].append(ref)

    def create_cow_sandbox(self, repo: Path):
        return clones.cow_sandbox(repo)
