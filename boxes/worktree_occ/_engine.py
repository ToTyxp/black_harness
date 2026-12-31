"""The WorktreeOccPort implementation and scope of each OCC lock."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any, Optional, Tuple
from uuid import uuid4

from contracts.policies.review_policy import GateExecutionPolicy
from contracts.primitives.runtime_env import resolve_config_dir, resolve_primary_worktree
from contracts.ports.guard_contract import BranchWorktreeStatus
from contracts.ports.worktree_contract import (
    BranchContract, BranchInstanceSnapshot, BranchReviewRecord, GitFenceCallable,
    MergeReceipt, VerifyResult, WorkerEvents, WorkerTurnCallable,
)
from vocab import BbxError, parse_run_id, parse_slice_id

from . import _clones as clones, _journals, _landing, _snapshots, _git as g, _merge, _review, _verify
from . import _budget, _gc, _delegations, _recast
from . import _lease_state as leases, _records
from ._leases import LeaseKernel
from ._rounds import RoundRequest, SliceRounds
from ._spec import (
    _bind_spec, _covers_protection, _manifest, _patched_spec, item_for, missing_spec,
    protection_keys, require_open, spec_fields, staged_round,
)
from ._status import _repository_status


def _ids(run_id, slice_id):
    return parse_run_id(run_id, phase="worktree"), parse_slice_id(slice_id, phase="worktree")


def _project_run(state, run):
    frozen = BranchContract(**run["branch_contract"])
    lease = _records.instance_lease(state, run["target_ref"], run["instance_id"], frozen)
    contract = asdict(_records.restore_contract(frozen, lease))
    contract["allowed_scope"] = list(contract["allowed_scope"])
    return {**run, "branch_contract": contract}


def _batch_receipt(state, run):
    return {"run_id": run["run_id"], "run": _project_run(state, run)}


def _spec_snapshot(value, version):
    snapshot = {"spec": value, "spec_version": version}
    # A stable writer projects the spec but preserves sibling fields on the slice.
    if "edits" in value:
        snapshot["inline_edits"] = True
    return snapshot


def _spec_update_reservation(item):
    """Return the reservation that restricts in-place edits to scope changes."""
    if not item or "reservation" not in item:
        return None
    row = item.get("lease")
    if row is None:
        # Group publication moves claimed siblings' leases into the run journal.
        if item.get("claimed"):
            return None
        raise BbxError("lease", "LEASE_REQUIRED", item["slice_id"])
    # A launch can fail on either side of PID handoff. Release settles both cases.
    if row["state"] == "ESCALATED" and row["detail"] == "JOB_HOST_START_FAILED" and not item["rounds"]:
        if item.get("host_released") is not True:
            raise BbxError("lease", "LEASE_REQUIRED", item["slice_id"])
        return None
    return None if item.get("claimed") else row


class WorktreeOccEngine(LeaseKernel, _delegations.Delegations):
    def __init__(
        self, worker_turn: WorkerTurnCallable, git_fence: Optional[GitFenceCallable] = None,
        hooks_dir: Optional[Path] = None, *, worker_events: WorkerEvents | None = None,
        validate_verify_command=None, active_cow_paths=None, config_dir: Path | None = None,
        write_user_output: Optional[Callable[..., None]] = None,
    ):
        self._config_dir = (config_dir or resolve_config_dir()).resolve()
        self._rounds = SliceRounds(worker_turn, worker_events, self.bind_lease, self._config_dir, git_fence)
        self._active_cow_paths = active_cow_paths
        self._fence = git_fence
        self._validate_verify_command = validate_verify_command
        self._write_user_output = write_user_output

    def _repository(self, repo):
        return g.repository(repo, config_dir=self._config_dir)

    check_budget = staticmethod(_budget.check_budget)

    def branch_configure(self, repo: Path, branch: str, contract: BranchContract, *, reset: bool = False,
                         base_specified: bool | None = None, coordinator: str | None = None):
        repo, state = self._repository(repo)
        return _journals.branch_configure(repo, state, _records.child_ref(branch), contract,
                                         reset=reset, base_specified=base_specified, coordinator=coordinator)

    primary_worktree = staticmethod(resolve_primary_worktree)

    def active_branch(self, repo: Path, branch: str):
        repo, state = self._repository(repo)
        return _journals.active_branch(repo, state, _records.child_ref(branch))

    def verified_delivery(self, repo: Path, snapshot: BranchInstanceSnapshot, verified_sha: str) -> BranchReviewRecord | None:
        repo, state = self._repository(repo)
        return _merge.verified_delivery(repo, state, snapshot, verified_sha)

    def open_branch_review(self, repo: Path, branch: str):
        repo, state = self._repository(repo)
        manager = _review.open_branch_review(repo, state, _records.child_ref(branch))
        return clones.configured_sandbox(manager, self._config_dir)

    def verify_checkout(self, checkout: Path, command: str, *,
                        gate_policy: Optional[GateExecutionPolicy] = None) -> VerifyResult:
        return _verify.verify_checkout(checkout, command, gate_policy=gate_policy, config_dir=self._config_dir)

    def commit_branch_review(self, repo: Path, review, report, *, out=None, agy_session_dir=None,
                             validate_output=None, gate_only_refresh: bool = False,
                             frozen_objective_reviewed: bool = False, plan_sha256: str | None = None,
                             prior_reviewed_sha: str | None = None, review_mode: str | None = None,
                             preflight_gate_ms: int | None = None, review_llm_ms: int | None = None):
        repo, state = self._repository(repo)
        return _review.commit_branch_review(repo, state, review, report, out=out, agy_session_dir=agy_session_dir,
                                             validate_output=validate_output, gate_only_refresh=gate_only_refresh,
                                             frozen_objective_reviewed=frozen_objective_reviewed,
                                             plan_sha256=plan_sha256, prior_reviewed_sha=prior_reviewed_sha,
                                             review_mode=review_mode, preflight_gate_ms=preflight_gate_ms,
                                             review_llm_ms=review_llm_ms, write_user_output=self._write_user_output)

    def batch_init(self, repo: Path, *, branch: str, goal: str = "", slices, run_id=None):
        repo, state = self._repository(repo)
        run_id = parse_run_id(uuid4().hex if run_id is None else run_id, phase="batch-init")
        target = _records.child_ref(branch)
        manifest = _manifest(repo, slices, run_id)
        with _journals.branch_policy(repo, state, target, run_id=run_id):
            _records.require_active_branch(state, target)
            run = state.run(run_id, required=False)
            if run is None:
                self._init_run(repo, state, run_id, target, goal, manifest)
            elif "request" in run:
                raise BbxError("lease", "LEASE_REQUIRED", run_id)
            elif (run["target_ref"], run.get("requested_goal", run["goal"]),
                  {sid: spec_fields(value) for sid, value in run["manifest"].items()}, run["planned_slices"]) != (
                target, goal, manifest, list(manifest)
            ):
                raise BbxError("batch-init", "RUN_MANIFEST_CONFLICT", run_id)
            elif run["landed"] is None and _records.instance(state, target) != run["instance_id"]:
                raise BbxError("batch-init", "BRANCH_INSTANCE_MISMATCH", target)
            return _batch_receipt(state, state.run(run_id))

    def _init_run(self, repo, state, run_id, target, goal, manifest, *, persist=True):
        if self._fence:
            self._fence(repo / ".git")
        if state.run_name_taken(run_id):
            raise BbxError("batch-init", "RUN_ID_CASE_CONFLICT", run_id)
        child_wt, _, base, snapshot = _snapshots.child(repo, state, target)
        delegation = _records.require_active_branch(state, target)
        if snapshot.merged_verified_sha:
            raise BbxError("batch-init", "BRANCH_INSTANCE_SEALED", target)
        run = {
            "created_at": _records.utc_now(),
            "run_id": run_id, "target_ref": target, "goal": snapshot.contract.goal or goal,
            "requested_goal": goal, "base_sha": base, "instance_id": snapshot.instance_id,
            "contract_version": snapshot.contract_version,
            "branch_contract": _snapshots.stored_contract(snapshot.contract),
            "child_wt": child_wt, "planned_slices": list(manifest), "manifest": manifest, "slices": {},
            "pending_landing": None, "pending_f3_landing": None, "landed": None, "partial_landed": None,
        }
        if delegation:
            run["delegation_generation"] = delegation.generation
            for value in manifest.values():
                if not _records.covers_delegation_scope(value["scope"]["allowed"], delegation.write_scope):
                    raise BbxError("delegate", "OUTSIDE_DELEGATION_SCOPE", target)
        if snapshot.reviews:
            last = snapshot.reviews[-1]
            if (last.contract_version == snapshot.contract_version and last.verdict == "ISSUES_FOUND"
                    and _review.plan_matches(snapshot.contract.plan, last)):
                run["prior_review"] = last.out_path
        for sid, value in manifest.items():
            run["slices"][sid] = {
                "slice_id": sid, **_spec_snapshot(_bind_spec(value, run), 1),
                "base_sha": base, "head_sha": base, "ready": True,
                "wt_real": str(g.worker_path(state, run_id, sid)), "rounds": [], "session_id": None,
                "pending_stage": None, "staged_oid": None, "staged_round_id": None, "pending_recast": None,
                "pending_rebase": None, "pending_f3_rebase": None, "generation": 1, "attempts_used": 0,
            }
        if persist:
            leases.save_run(state, run)
        return run

    def run_slice(self, repo: Path, run_id: str, slice_id: str, *, model=None, effort=None, auto_stage=False,
                  continue_turn=False, note="", findings=None, expect_round=None, max_attempts=1,
                  fresh_session=False, rebase_target=False):
        run_id, slice_id = _ids(run_id, slice_id)
        repo, state = self._repository(repo)
        return self._rounds.run(RoundRequest(
            repo, state, run_id, slice_id, model=model, effort=effort, auto_stage=auto_stage,
            work_retry=continue_turn and findings is None and not fresh_session,
            continuation=continue_turn, expect_round=expect_round, note=note, findings=findings,
            max_attempts=max_attempts, fresh_session=fresh_session, rebase_target=rebase_target,
        ))

    def reverify_slice(self, repo: Path, run_id: str, slice_id: str, *, auto_stage=False, expect_round=None, note=""):
        run_id, slice_id = _ids(run_id, slice_id)
        repo, state = self._repository(repo)
        return self._rounds.run(RoundRequest(
            repo, state, run_id, slice_id, auto_stage=auto_stage, reverify=True, expect_round=expect_round, note=note,
        ))

    def update_spec(self, repo: Path, run_id: str, slice_id: str, *, patch):
        run_id, slice_id = _ids(run_id, slice_id)
        if not isinstance(patch, Mapping):
            raise BbxError("spec", "INVALID_SPEC_PATCH", "Expected a specification patch object")
        _, state = self._repository(repo)
        with state.slice_transaction(run_id, slice_id):
            run = state.run(run_id)
            _records.require_active_branch(state, run["target_ref"], run=run)
            item = run["slices"].get(slice_id)
            row = _spec_update_reservation(item)
            if row is not None:
                if leases.projected(row).state != "ACTIVE" or not patch or patch.keys() - {"scope"}:
                    raise BbxError("lease", "LEASE_REQUIRED", slice_id)
                leases.require_owner(run, item, row["lease_id"])
            else:
                item = item_for(run, slice_id)
                leases.prepare_manual(run, item)
            require_open(run, item)
            value = _patched_spec(item, run, patch)
            if value["scope"] != item["spec"]["scope"]:
                allowed = value["scope"]["allowed"]
                leases.require_available(state, run, allowed, exclude=row["lease_id"] if row else None)
                if row:
                    if not allowed:
                        raise BbxError("spec", "SPEC_INCOMPLETE", "scope")
                    row["write_scope"] = allowed
            snapshot = _snapshots.load_branch_snapshot(state, run["target_ref"])
            if snapshot is not None and snapshot.instance_id == run["instance_id"]:
                required = protection_keys(snapshot.contract.protect)
                if not _covers_protection(value, required):
                    raise BbxError("spec", "BRANCH_PROTECTION_REQUIRED",
                                   "The updated scope must include the current branch protection.")
            if value != item["spec"]:
                _recast.supersede_legacy(state.primary, run, item, value)
                item.update(_spec_snapshot(value, item["spec_version"] + 1))
                leases.save_run(state, run)
            return {"run_id": run_id, "slice_id": slice_id, "spec_version": item["spec_version"], "spec": value,
                    "missing": missing_spec(run, item)}

    def recast_slice(self, repo: Path, run_id: str, slice_id: str, *, reason=""):
        run_id, slice_id = _ids(run_id, slice_id)
        repo, state = self._repository(repo)
        with state.slice_transaction(run_id, slice_id):
            run = state.run(run_id)
            _records.require_active_branch(state, run["target_ref"], run=run)
            return _recast.recast(repo, state, run, slice_id, reason, self._fence)

    def land_batch(self, repo: Path, run_id: str, *, handoff=False):
        run_id = parse_run_id(run_id, phase="land")
        repo, state = self._repository(repo)
        landed = _landing.land(repo, state, run_id, handoff=handoff)
        return {"run_id": run_id, **landed}

    def takeover_delegation(self, repo, *, branch, draft_sha):
        repo, state = self._repository(repo)
        return _merge.takeover(repo, state, branch, draft_sha)

    def merge_main(self, repo: Path, branch: str, verified_sha: str, *, cleanup=False, confirm=None) -> MergeReceipt:
        repo, state = self._repository(repo)
        return _merge.merge(repo, state, branch, verified_sha, cleanup=cleanup, confirm=confirm)

    def merge_branch(self, repo: Path, branch: str, verified_sha: str, *, cleanup=False) -> MergeReceipt:
        repo, state = self._repository(repo)
        return _merge.merge_branch(repo, state, branch, verified_sha, cleanup=cleanup)

    def status(self, repo: Path, run_id: Optional[str] = None, slice_id: Optional[str] = None, *,
               branch: Optional[str] = None, include_history: bool = True) -> Mapping[str, Any]:
        repo, state = self._repository(repo)
        if run_id is None:
            if slice_id is not None:
                raise BbxError("status", "RUN_REQUIRED", "A slice ID requires a run ID")
            return _repository_status(repo, state, branch=branch, include_history=include_history)
        run = state.run(parse_run_id(run_id, phase="status"))
        if slice_id is not None:
            slice_id = parse_slice_id(slice_id, phase="status")
            run["slices"] = {slice_id: item_for(run, slice_id)}
        if not include_history:
            for item in run["slices"].values():
                item["rounds"] = item["rounds"][-1:]
        return {"run": _project_run(state, run) if "delegation_generation" in run else run}

    def resolve_child_worktree(self, repo: Path, branch: str) -> Optional[BranchWorktreeStatus]:
        try:
            repo, state = self._repository(repo)
            target = _records.child_ref(branch)
            expected = _snapshots.child_path(state, target)
            snapshot = _snapshots.load_branch_snapshot(state, target)
            registered = snapshot is not None and _snapshots.registered_child(repo, state, target) is not None
            lease = _records.for_child(state, snapshot) if snapshot and snapshot.contract.delegation_id else None
            return BranchWorktreeStatus(child_wt=expected, registered=registered,
                                        protect=snapshot.contract.protect if snapshot else (),
                                        base_ref=snapshot.contract.base_ref if snapshot else g.MAIN_REF,
                                        delegation_id=lease.delegation_id if lease else "",
                                        delegation_generation=lease.generation if lease else 0,
                                        delegation_state=lease.state if lease else "",
                                        delegation_parent_ref=snapshot.contract.base_ref if lease else "",
                                        allowed_scope=lease.write_scope if lease else (),
                                        active_delegation_scopes=_records.active_scopes(state, target),
                                        active_worker_scopes=leases.worker_scopes(state, target))
        except (BbxError, KeyError, OSError, RuntimeError, StopIteration, TypeError, ValueError):
            return None

    def run_matches_branch(
        self, repo: Path, run_id: str, branch: str, required_protect: Tuple[str, ...] = (),
        *, slice_patch=None,
    ) -> bool:
        try:
            run_id = parse_run_id(run_id, phase="worktree")
            _, state = self._repository(repo)
            target = _records.child_ref(branch)
            identity = _records.instance(state, target)
            run = state.run(run_id)
            if (identity is None
                    or identity != run.get("instance_id") or run.get("target_ref") != target):
                return False
            _records.require_active_branch(state, target, run=run)
            required = protection_keys(required_protect)
            if slice_patch is not None:
                sid, patch = slice_patch
                item = run["slices"][sid]
                if not item["ready"] and "reservation" not in item:
                    return False
                value = _patched_spec(item, run, patch)
                _records.require_active_branch(state, target, run=run, scope=value["scope"]["allowed"])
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

    def gc(self, repo: Path, *, apply: bool = False, instance_ids: Sequence[str] = ()):
        return _gc.collect(repo, self._fence, self._active_cow_paths, apply, instance_ids, self._config_dir)

    def create_cow_sandbox(self, repo: Path):
        return clones.configured_sandbox(clones.cow_sandbox(repo), self._config_dir)
