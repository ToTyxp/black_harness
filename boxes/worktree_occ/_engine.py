"""The WorktreeOccPort implementation and scope of each OCC lock."""

from collections.abc import Mapping
from pathlib import Path
import shutil
from typing import Callable, Optional
from uuid import uuid4

from contracts.worktree_contract import ChildWorktreeInfo, GitFenceCallable, WorkerTurnCallable
from vocab import BbxError, parse_run_id, parse_slice_id

from . import _clones as clones, _delivery as delivery, _git as g
from ._rounds import SliceRounds, item_for, latest, missing_spec, require_open, spec
from ._state import directory, sync_directory


def _ids(run_id, slice_id):
    return parse_run_id(run_id, phase="worktree"), parse_slice_id(slice_id, phase="worktree")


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
        seatbelt_denied_paths: Optional[Callable[[], frozenset[str]]] = None, hooks_dir: Optional[Path] = None,
    ):
        hooks = Path(hooks_dir if hooks_dir is not None else Path(__file__).parent / "hooks").resolve()
        self._rounds = SliceRounds(worker_turn, git_fence, seatbelt_denied_paths)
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
                clones.create_worker(repo, Path(item["wt_real"]), run["base_sha"], run_id, sid, self._hooks, self._fence)
                with state.run_lock(run_id):
                    run = state.run(run_id)
                    run["slices"][sid]["ready"] = True
                    state.save_run(run)
        return {"run_id": run_id, "run": state.run(run_id)}

    def _init_run(self, repo, state, run_id, target, goal, manifest):
        child_wt, _, _, base, instance = delivery.child(repo, state, target)
        run = {"run_id": run_id, "target_ref": target, "goal": goal, "base_sha": base, "instance_id": instance,
               "child_wt": child_wt, "planned_slices": list(manifest), "manifest": manifest, "slices": {},
               "pending_landing": None, "landed": None}
        for sid, value in manifest.items():
            run["slices"][sid] = {
                "slice_id": sid, "spec": value, "spec_version": 1, "head_sha": base, "ready": False,
                "wt_real": str(clones.worker_path(state, run_id, sid)), "rounds": [], "session_id": None,
                "pending_stage": None, "staged_oid": None, "staged_round_id": None, "pending_recast": None,
            }
        with state.policy_lock():
            if any(other["run_id"].casefold() == run_id.casefold() for other in state.records("runs")):
                raise BbxError("batch-init", "RUN_ID_CASE_CONFLICT", run_id)
            if delivery.instance(state, target) != instance:
                raise BbxError("batch-init", "BRANCH_INSTANCE_MISMATCH", target)
            state.save_run(run)
        return run

    def run_slice(self, repo: Path, run_id: str, slice_id: str, *, model=None, effort=None, auto_stage=False,
                  continue_turn=False, note="", findings=None, expect_round=None):
        run_id, slice_id = _ids(run_id, slice_id)
        repo, state = g.repository(repo)
        return self._rounds.run(repo, state, run_id, slice_id, model=model, effort=effort, auto_stage=auto_stage,
                                continuation=continue_turn, reverify=False, expect_round=expect_round,
                                note=note, findings=findings)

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
            clones.create_worker(repo, wt, run["base_sha"], run_id, slice_id, self._hooks, self._fence)
            with state.run_lock(run_id):
                run = state.run(run_id)
                item = item_for(run, slice_id)
                previous = latest(item)
                if previous and previous["state"] == "started":
                    previous.update(state="finished", ok=False, reason="SLICE_RECAST")
                item.update(pending_recast=None, head_sha=run["base_sha"], session_id=None)
                item.setdefault("recasts", []).append(pending)
                state.save_run(run)
            return {"run_id": run_id, "slice_id": slice_id, "head_sha": run["base_sha"], **pending}

    def land_batch(self, repo: Path, run_id: str, *, cleanup=False):
        run_id = parse_run_id(run_id, phase="land")
        repo, state = g.repository(repo)
        run = delivery.land(repo, state, run_id)
        result = {"run_id": run_id, **run["landed"]}
        if cleanup:
            warnings = []
            for sid in run["planned_slices"]:
                try:
                    with state.slice_lock(run_id, sid):
                        if warning := self._cleanup_worker(run, sid):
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

    def _reclaimable(self, run, sid):
        item = run["slices"][sid]
        wt = Path(item["wt_real"])
        clones.inspect_worker(wt, run["run_id"], sid, self._fence)
        staged = item["staged_oid"]
        if not staged or g.head(wt) != staged or not g.clean(wt, expected=staged, worker=True):
            return False
        refs = g.line(wt, "for-each-ref", "--format=%(objectname) %(symref) %(refname)").splitlines()
        for row in refs:
            oid, symref, ref = row.split(" ", 2)
            if symref or ref == "refs/stash" or not g.ancestor(wt, oid, staged):
                return False
        return True

    def _cleanup_worker(self, run, sid):
        wt = Path(run["slices"][sid]["wt_real"])
        try:
            if not wt.exists():
                return None
            if not self._reclaimable(run, sid):
                raise BbxError("cleanup", "UNPRESERVED_WORKTREE", str(wt))
            shutil.rmtree(wt)
        except (BbxError, OSError) as exc:
            return {"slice_id": sid, "detail": str(exc)}
        return None

    def gc(self, repo: Path, *, apply=False):
        repo, state = g.repository(repo)
        inventory = {"clones": [], "refs": [], "removed_clones": [], "removed_refs": []}
        for run in state.records("runs"):
            run_id = run["run_id"]
            for sid, item in run["slices"].items():
                landed = run["landed"]
                oid = item["staged_oid"]
                wt = Path(item["wt_real"])
                try:
                    if apply and landed:
                        with state.slice_lock(run_id, sid):
                            self._collect(repo, run, sid, wt, oid, inventory, apply=True)
                    else:
                        self._collect(repo, run, sid, wt, oid, inventory, apply=False)
                except (OSError, BbxError) as exc:
                    inventory.setdefault("warnings", []).append({"slice_id": sid, "detail": str(exc)})
        return inventory

    def _collect(self, repo, run, sid, wt, oid, inventory, *, apply):
        landed = run["landed"]
        branches = g.line(repo, "for-each-ref", "--format=%(objectname)", "refs/heads").splitlines()
        preserved = bool(landed and any(g.ancestor(repo, landed["landed_oid"], tip) for tip in branches))
        if wt.is_dir():
            reclaimable = preserved and self._reclaimable(run, sid)
            inventory["clones"].append({"wt_real": str(wt), "reclaimable": reclaimable})
            if apply and reclaimable:
                shutil.rmtree(wt)
                inventory["removed_clones"].append(str(wt))
        for ref in (g.staged_ref(run["run_id"], sid), g.imported_ref(run["run_id"], sid)):
            if current := g.ref_oid(repo, ref):
                reclaimable = preserved and current == oid
                inventory["refs"].append({"ref": ref, "oid": current, "reclaimable": reclaimable})
                if apply and reclaimable:
                    g.git(repo, "update-ref", "--no-deref", "-d", ref, current)
                    inventory["removed_refs"].append(ref)

    def create_cow_sandbox(self, repo: Path):
        return clones.cow_sandbox(repo)
