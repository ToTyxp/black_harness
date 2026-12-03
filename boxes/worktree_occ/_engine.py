"""The WorktreeOccPort implementation and scope of each OCC lock."""

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed, wait
from math import isfinite
from pathlib import Path
import shutil
from time import monotonic
from typing import Optional
from uuid import uuid4

from contracts.worktree_contract import DEFAULT_HEAD_START_SEC, ChildWorktreeInfo, GitFenceCallable, WorkerTurnCallable
from vocab import BbxError, parse_run_id, parse_slice_id

from . import _clones as clones, _delivery as delivery, _git as g
from ._rounds import SliceRounds, item_for, latest, missing_spec, require_open, slice_base, spec
from ._state import sync_directory


def _ids(run_id, slice_id):
    return parse_run_id(run_id, phase="worktree"), parse_slice_id(slice_id, phase="worktree")


def _rmtree_worker(wt: Path) -> None:
    task_tmp = wt / ".task-tmp"
    if task_tmp.is_dir() and not task_tmp.is_symlink():
        task_tmp.chmod(0o700)
        for entry in task_tmp.rglob("*"):
            if not entry.is_symlink():
                entry.chmod(0o700 if entry.is_dir() else 0o600)
    shutil.rmtree(wt)


def _manifest(repo, slices, run_id):
    manifest = {}
    seen = set()
    for raw in slices:
        if not isinstance(raw, Mapping):
            raise BbxError("batch-init", "INVALID_SLICE", "Expected a slice object")
        sid = parse_slice_id(raw.get("slice_id"), phase="batch-init")
        if sid.casefold() in seen:
            raise BbxError("batch-init", "DUPLICATE_SLICE", sid)
        g.git(repo, "check-ref-format", f"refs/heads/work/{run_id}/{sid}")
        flat = {key: value for key, value in raw.items() if key != "slice_id"}
        if "spec" in flat and len(flat) != 1:
            raise BbxError("batch-init", "AMBIGUOUS_SPEC", sid)
        manifest[sid] = spec(flat.get("spec", flat))
        seen.add(sid.casefold())
    if not manifest:
        raise BbxError("batch-init", "INVALID_SLICES", "Expected at least one slice")
    return manifest


class WorktreeOccEngine:
    def __init__(
        self, worker_turn: WorkerTurnCallable, git_fence: Optional[GitFenceCallable] = None,
        hooks_dir: Optional[Path] = None,
    ):
        hooks = Path(hooks_dir if hooks_dir is not None else Path(__file__).parent / "hooks").resolve()
        self._rounds = SliceRounds(worker_turn, git_fence)
        self._fence = git_fence
        self._hooks = hooks

    def child_create(self, repo: Path, branch: str) -> ChildWorktreeInfo:
        repo, state = g.repository(repo)
        return ChildWorktreeInfo(*delivery.child(repo, state, delivery.child_ref(branch)))

    def batch_init(self, repo: Path, *, branch: str, goal: str, slices, run_id=None):
        repo, state = g.repository(repo)
        run_id = parse_run_id(uuid4().hex if run_id is None else run_id, phase="batch-init")
        target = delivery.child_ref(branch)
        manifest = _manifest(repo, slices, run_id)
        with state.run_lock(run_id):
            run = state.run(run_id, required=False)
            if run is None:
                run = self._init_run(repo, state, run_id, target, goal, manifest)
            elif (run["target_ref"], run["goal"], run["manifest"], run["planned_slices"]) != (
                target, goal, manifest, list(manifest)
            ):
                raise BbxError("batch-init", "RUN_MANIFEST_CONFLICT", run_id)
            if all(item["ready"] for item in run["slices"].values()):
                return {"run_id": run_id, "run": run}
        for sid in manifest:
            with state.slice_lock(run_id, sid, blocking=True):
                run = state.run(run_id)
                item = run["slices"][sid]
                if item["ready"]:
                    continue
                if delivery.instance(state, target) != run["instance_id"]:
                    raise BbxError("batch-init", "BRANCH_INSTANCE_MISMATCH", target)
                clones.create_worker(repo, Path(item["wt_real"]), slice_base(run, item),
                                     run_id, sid, self._hooks, self._fence)
                with state.run_lock(run_id):
                    run = state.run(run_id)
                    run["slices"][sid]["ready"] = True
                    state.save_run(run)
        return {"run_id": run_id, "run": state.run(run_id)}

    def _init_run(self, repo, state, run_id, target, goal, manifest):
        child_wt, _, _, base, instance = delivery.child(repo, state, target)
        run = {"run_id": run_id, "target_ref": target, "goal": goal, "base_sha": base, "instance_id": instance,
               "child_wt": child_wt, "planned_slices": list(manifest), "manifest": manifest, "slices": {},
               "pending_landing": None, "landed": None, "partial_landed": None}
        for sid, value in manifest.items():
            run["slices"][sid] = {
                "slice_id": sid, "spec": value, "spec_version": 1, "base_sha": base, "head_sha": base, "ready": False,
                "wt_real": str(clones.worker_path(state, run_id, sid)), "rounds": [], "session_id": None,
                "pending_stage": None, "staged_oid": None, "staged_round_id": None, "pending_recast": None,
                "pending_rebase": None, "pending_race": None,
            }
        with state.policy_lock():
            if any(other["run_id"].casefold() == run_id.casefold() for other in state.records("runs")):
                raise BbxError("batch-init", "RUN_ID_CASE_CONFLICT", run_id)
            if delivery.instance(state, target) != instance:
                raise BbxError("batch-init", "BRANCH_INSTANCE_MISMATCH", target)
            state.save_run(run)
        return run

    def run_slice(self, repo: Path, run_id: str, slice_id: str, *, model=None, effort=None, auto_stage=False,
                  continue_turn=False, note="", findings=None, expect_round=None, max_attempts=1, race=1,
                  fresh_session=False, rebase_target=False):
        run_id, slice_id = _ids(run_id, slice_id)
        repo, state = g.repository(repo)
        return self._rounds.run(repo, state, run_id, slice_id, model=model, effort=effort, auto_stage=auto_stage,
                                continuation=continue_turn, reverify=False, expect_round=expect_round,
                                note=note, findings=findings, max_attempts=max_attempts, race=race,
                                fresh_session=fresh_session, rebase_target=rebase_target, hooks=self._hooks)

    def run_batch(self, repo: Path, run_id: str, *, model=None, effort=None, auto_stage=False, max_attempts=2,
                  head_start_sec=DEFAULT_HEAD_START_SEC):
        start = monotonic()
        run_id = parse_run_id(run_id, phase="run-batch")
        repo, state = g.repository(repo)
        planned = state.run(run_id)["planned_slices"]
        if (not isinstance(head_start_sec, (int, float)) or not isfinite(head_start_sec) or head_start_sec < 0):
            raise BbxError("run-batch", "INVALID_HEAD_START", "Expected a finite nonnegative number of seconds")

        def dispatch(sid):
            started = monotonic()
            try:
                receipt = self.run_slice(repo, run_id, sid, model=model, effort=effort, auto_stage=auto_stage,
                                         max_attempts=max_attempts)
            except BbxError as exc:
                receipt = {**exc.to_payload(), "run_id": run_id, "slice_id": sid, "reason": exc.code}
            return receipt, monotonic() - started

        wakeups = 0
        outcome = {}
        with ThreadPoolExecutor(max_workers=len(planned)) as pool:
            futures = {pool.submit(dispatch, planned[0]): planned[0]}
            if len(planned) > 1 and head_start_sec:
                wait(futures, timeout=head_start_sec)
                wakeups += 1
            futures.update((pool.submit(dispatch, sid), sid) for sid in planned[1:])
            for future in as_completed(futures):
                outcome[futures[future]] = future.result()
                wakeups += 1
        results, durations = zip(*(outcome[sid] for sid in planned))
        wall = monotonic() - start
        wall_ms = max(0, round(wall * 1000))
        crit_ms = max(0, round(max(durations) * 1000))
        speedup = round(max(0.0, sum(durations)) / wall, 3) if wall_ms > 0 and wall > 0 else 1.0
        breakers = [result for result in results if
                    "loop_breaker" in result.get("reason", "").lower()
                    or result.get("turn", {}).get("metrics", {}).get("loop_breaker")
                    or result.get("turn", {}).get("metrics", {}).get("loop_breakers_tripped")]
        return {"ok": all(result["ok"] for result in results), "run_id": run_id, "results": list(results),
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
            value = spec({**item["spec"], **patch})
            if value != item["spec"]:
                item.update(spec=value, spec_version=item["spec_version"] + 1)
                state.save_run(run)
            return {"run_id": run_id, "slice_id": slice_id, "spec_version": item["spec_version"], "spec": value,
                    "missing": missing_spec(value)}

    def stage_slice(self, repo: Path, run_id: str, slice_id: str, *, cleanup=False):
        run_id, slice_id = _ids(run_id, slice_id)
        repo, state = g.repository(repo)
        with state.slice_lock(run_id, slice_id):
            result = self._rounds.stage(repo, state, run_id, slice_id)
            if cleanup:
                warning = self._cleanup_worker(state.run(run_id), slice_id)
                if warning:
                    result["warnings"] = [warning]
            return result

    def recast_slice(self, repo: Path, run_id: str, slice_id: str, *, reason=""):
        run_id, slice_id = _ids(run_id, slice_id)
        repo, state = g.repository(repo)
        with state.slice_lock(run_id, slice_id):
            with state.run_lock(run_id):
                run = state.run(run_id)
                item = item_for(run, slice_id)
                pending = item["pending_recast"]
                wt = Path(item["wt_real"])
                if not pending:
                    require_open(run, item)
                    clones.inspect_worker(wt, run_id, slice_id, self._fence)
                    pending = {"archive": str(wt.parent / f".recast-{uuid4().hex}"), "reason": reason,
                               "previous_head_sha": g.head(wt)}
                    item["pending_recast"] = pending
                    state.save_run(run)
            archive = Path(pending["archive"])
            if not archive.exists():
                wt.rename(archive)
                sync_directory(wt.parent)
            base = slice_base(run, item)
            clones.create_worker(repo, wt, base, run_id, slice_id, self._hooks, self._fence)
            with state.run_lock(run_id):
                run = state.run(run_id)
                item = item_for(run, slice_id)
                previous = latest(item)
                if previous and previous["state"] == "started":
                    previous.update(state="finished", ok=False, reason="SLICE_RECAST")
                item.update(pending_recast=None, head_sha=base, session_id=None)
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
                        if warning := self._cleanup_worker(state.run(run_id), sid):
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
        _, state = g.repository(repo)
        if run_id is None:
            if slice_id is not None:
                raise BbxError("status", "RUN_REQUIRED", "A slice ID requires a run ID")
            return {"runs": state.records("runs"), "merges": state.records("merges")}
        run = state.run(parse_run_id(run_id, phase="status"))
        if slice_id is not None:
            slice_id = parse_slice_id(slice_id, phase="status")
            run["slices"] = {slice_id: item_for(run, slice_id)}
        return {"run": run}

    def matches_slice_worktree(self, repo: Path, run_id: str, slice_id: str, worktree: Path) -> bool:
        try:
            run_id, slice_id = _ids(run_id, slice_id)
            _, state = g.repository(repo)
            item = item_for(state.run(run_id), slice_id)
            expected = clones.worker_path(state, run_id, slice_id)
            path = Path(worktree)
            return (not item["pending_recast"] and str(expected) == item["wt_real"] and
                    path.resolve(strict=True) == expected and expected.is_dir() and not expected.is_symlink())
        except (BbxError, OSError, RuntimeError, TypeError):
            return False

    def _cleanup_worker(self, run, sid):
        item = run["slices"][sid]
        wt = Path(item["wt_real"])
        try:
            if not wt.exists():
                return None
            staged = item["staged_oid"]
            if not staged or not clones.reclaimable(wt, run["run_id"], sid, self._fence, expected=staged):
                raise BbxError("cleanup", "UNPRESERVED_WORKTREE", str(wt))
            _rmtree_worker(wt)
        except (BbxError, OSError) as exc:
            return {"slice_id": sid, "detail": str(exc)}
        return None

    def gc(self, repo: Path, *, apply=False):
        repo, state = g.repository(repo)
        inventory = {"clones": [], "refs": [], "removed_clones": [], "removed_refs": []}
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
        stable = not any(item.get(key) for key in ("pending_stage", "pending_race", "pending_rebase", "pending_recast"))
        if wt.is_dir() or wt.is_symlink():
            reclaimable = disposed and stable and clones.reclaimable(
                wt, run_id, sid, self._fence, expected=item["head_sha"],
            )
            inventory["clones"].append({"wt_real": str(wt), "reclaimable": reclaimable})
            if apply and reclaimable:
                _rmtree_worker(wt)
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
