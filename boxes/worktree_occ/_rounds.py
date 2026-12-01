"""Slice specification, round execution, recovery and staging."""

from collections.abc import Mapping
from dataclasses import asdict
import json
from pathlib import Path

from contracts.runner_contract import WORKER_RECEIPT_SCHEMA, TurnRequest, TurnResult
from contracts.worktree_contract import SliceScope, SliceSpec
from vocab import BbxError

from . import _clones as clones, _git as g, _verify
from .hooks.rules import repo_path, scope_patterns


def spec(raw):
    if isinstance(raw, SliceSpec):
        raw = asdict(raw)
    if not isinstance(raw, Mapping):
        raise BbxError("spec", "BAD_SLICE_SPEC", "Expected a slice specification object")
    scope = raw.get("scope", {})
    if isinstance(scope, SliceScope):
        scope = asdict(scope)
    try:
        if not isinstance(scope, Mapping) or scope.keys() - {"allowed", "protected"}:
            raise ValueError("Scope uses allowed and protected path arrays")
        normalized = {"scope": {key: scope_patterns(scope.get(key, ())) for key in ("allowed", "protected")}}
        for key in ("intent", "verify_cmd", "objective", "tradeoff_bias"):
            value = raw.get(key, "")
            if not isinstance(value, str):
                raise ValueError(f"{key} must be a string")
            if value or key in ("intent", "verify_cmd"):
                normalized[key] = value.strip()
        for key in ("context_refs", "acceptance", "disambiguation"):
            values = raw.get(key, ())
            if key == "disambiguation" and isinstance(values, str):
                values = (values,) if values.strip() else ()
            if not isinstance(values, (list, tuple)) or any(not isinstance(value, str) or not value.strip()
                                                           for value in values):
                raise ValueError(f"{key} must be an array of nonempty strings")
            normalized[key] = [repo_path(path) for path in values] if key == "context_refs" else list(values)
        return normalized
    except ValueError as exc:
        raise BbxError("spec", "BAD_SLICE_SPEC", str(exc)) from exc


def missing_spec(value):
    return [key for key in ("intent", "verify_cmd", "scope") if not (
        value[key] if key != "scope" else value["scope"]["allowed"]
    )]


def item_for(run, sid):
    if sid not in run["slices"]:
        raise BbxError("state", "SLICE_NOT_FOUND", sid)
    item = run["slices"][sid]
    if not item["ready"]:
        raise BbxError("state", "SLICE_NOT_READY", sid)
    return item


def require_open(run, item):
    if run["landed"] is not None or run["pending_landing"] is not None:
        raise BbxError("run", "RUN_CLOSED", run["run_id"])
    if item["staged_oid"] or item["pending_stage"]:
        raise BbxError("run", "SLICE_ALREADY_STAGED", item["slice_id"])
    if item["pending_recast"]:
        raise BbxError("run", "RECAST_INTERRUPTED", item["slice_id"])


def latest(item):
    return item["rounds"][-1] if item["rounds"] else None


WORKER_HARNESS_INSTRUCTIONS = (
    "Work inside this isolated slice checkout and follow the repository's own AGENTS.md or CLAUDE.md for domain style.\n"
    "- Read repository-relative context_refs first. Write only within scope.allowed and never modify scope.protected, .git/, or .task-tmp/.\n"
    "- Keep scratch files inside .task-tmp/ or $TMPDIR, redirect build outputs to $TMPDIR when supported, and leave a clean checkout before returning.\n"
    "- Commit logical steps with ./.task-tmp/bbx-step-git add and ./.task-tmp/bbx-step-git commit using '<feat|fix|refactor|test|docs|chore>(<slice_id>): <summary>' followed by 'Intent: ...', 'Approach: ...', and 'Verify: ...' lines (the commit-msg hook stamps BBX round trailers).\n"
    "- Treat the frozen verify_cmd as the verification ceiling for this slice; the host re-verifies the committed tree in an isolated Seatbelt sandbox.\n"
    "- If a check hits a sandbox limit (no network, port/socket bind denied, or missing browser), stop waiting immediately: record optional check limits in assumptions, or set state to 'blocked' with the command and error in summary when verify_cmd itself is blocked.\n"
    "- Return only a JSON object matching {\"state\": \"completed\"|\"blocked\"|\"failed\", \"summary\": \"...\", \"assumptions\": [...]}."
)


def _prompt(run, item, attempt, note, findings):
    payload = {
        "run_id": run["run_id"], "slice_id": item["slice_id"], "round_id": attempt["round_id"],
        "base_sha": run["base_sha"], "goal": run["goal"], "expected_head_sha": attempt["expected_head_sha"],
        "spec_version": attempt["spec_version"], **attempt["spec"], "findings": findings or "", "note": note,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _turn_data(turn):
    return {"ok": turn.ok, "exit_code": turn.exit_code, "session_id": turn.session_id,
            "worker_state": turn.worker_state, "summary": turn.summary,
            "assumptions": list(turn.assumptions), "phase": turn.phase,
            "reason": turn.reason, "detail": turn.detail,
            "preflight_event_id": turn.preflight_event_id}


class SliceRounds:
    def __init__(self, worker_turn, fence, denied_paths):
        self.worker_turn = worker_turn
        self.fence = fence
        self.denied_paths = denied_paths

    def _start(self, repo, state, run_id, sid, expect_round, continuation, reverify):
        with state.run_lock(run_id):
            run = state.run(run_id)
            item = item_for(run, sid)
            require_open(run, item)
            previous = latest(item)
            number = len(item["rounds"])
            if expect_round is not None and expect_round != (number or None):
                raise BbxError("round", "ROUND_CONFLICT", f"Expected {expect_round}, found {number or None}")
            if continuation and not previous:
                raise BbxError("round", "NO_ROUND_TO_CONTINUE", sid)
            if missing := missing_spec(item["spec"]):
                raise BbxError("spec", "SPEC_INCOMPLETE", ", ".join(missing))
            interrupted = previous and previous["state"] == "started"
            can_reverify = reverify and previous and (
                previous["dispatch_kind"] == "reverify" or previous.get("turn", {}).get("worker_state") == "completed"
            )
            if interrupted and not (continuation or can_reverify):
                raise BbxError("round", "ROUND_INTERRUPTED", previous["round_id"])
        if interrupted:
            self._recover(repo, state, run, item, previous)
        with state.run_lock(run_id):
            run = state.run(run_id)
            item = item_for(run, sid)
            require_open(run, item)
            if reverify and not self._candidate(item, run["base_sha"]):
                raise BbxError("reverify", "NO_COMPLETED_CANDIDATE", sid)
            if missing := missing_spec(item["spec"]):
                raise BbxError("spec", "SPEC_INCOMPLETE", ", ".join(missing))
            attempt = {
                "round_id": f"r{number + 1}", "state": "started", "spec_version": item["spec_version"],
                "spec": item["spec"], "expected_head_sha": item["head_sha"],
                "dispatch_kind": "reverify" if reverify else "worker",
                "session_id": item["session_id"] if continuation or reverify else None,
            }
            item["rounds"].append(attempt)
            state.save_run(run)
        return run, item, attempt

    @staticmethod
    def _candidate(item, base):
        head = item["head_sha"]
        return head != base and any(row.get("pinned_oid") == head and row.get("fence_ok")
                                    and row.get("turn", {}).get("worker_state") == "completed"
                                    and row["turn"]["ok"] for row in item["rounds"])

    def _save(self, state, run_id, sid, attempt, *, finished):
        with state.run_lock(run_id):
            run = state.run(run_id)
            item = item_for(run, sid)
            previous = latest(item)
            if previous["round_id"] != attempt["round_id"] or previous["state"] != "started":
                raise BbxError("round", "ROUND_CONFLICT", sid)
            item["rounds"][-1] = attempt
            if finished:
                item["head_sha"] = attempt["head_sha"]
                item["session_id"] = attempt["turn"]["session_id"] or attempt["session_id"]
            state.save_run(run)

    def _audit(self, repo, run, item, attempt, *, clean):
        return clones.audit(repo, Path(item["wt_real"]), run, item, attempt, self.fence, clean=clean)

    def _recover(self, repo, state, run, item, previous):
        turn = previous.get("turn") or _turn_data(TurnResult(False, 75, session_id=previous["session_id"]))
        recovered = {**previous, "turn": turn, "state": "finished", "ok": False,
                     "head_sha": item["head_sha"], "reason": "ROUND_INTERRUPTED"}
        try:
            recovered.update(self._audit(repo, run, item, previous, clean=False))
        except BbxError as exc:
            recovered["recovery_error"] = exc.to_payload()
        self._save(state, run["run_id"], item["slice_id"], recovered, finished=True)

    def run(self, repo, state, run_id, sid, *, model, effort, auto_stage, continuation, reverify, expect_round, note, findings):
        with state.slice_lock(run_id, sid):
            run, item, attempt = self._start(repo, state, run_id, sid, expect_round, continuation, reverify)
            wt = Path(item["wt_real"])
            attempt.update(note=note, findings=findings)
            if reverify:
                turn = TurnResult(True, 0, session_id=attempt["session_id"], worker_state="completed")
            else:
                clones.configure_round(wt, run_id, sid, attempt["round_id"], attempt["spec"]["scope"], self.fence)
                request = TurnRequest(
                    cwd=str(wt), repo=str(repo), prompt=_prompt(run, item, attempt, note, findings),
                    sandbox="worktree", model=model, effort=effort,
                    instructions=WORKER_HARNESS_INSTRUCTIONS,
                    output_schema=WORKER_RECEIPT_SCHEMA, session_id=attempt["session_id"],
                )
                try:
                    turn = self.worker_turn(request)
                except Exception as exc:
                    turn = TurnResult(False, 75, session_id=request.session_id, reason="TURN_INTERRUPTED",
                                      detail=str(exc), can_retry_salvage=True)
            attempt["turn"] = _turn_data(turn)
            self._save(state, run_id, sid, attempt, finished=False)
            result = {**attempt, "state": "finished", "ok": False, "staged": False,
                      "worker_state": turn.worker_state, "head_sha": item["head_sha"], "fence_ok": False}
            completed = turn.ok and turn.worker_state == "completed"
            if not completed:
                result["reason"] = turn.reason or "WORKER_NOT_COMPLETED"
            if completed or turn.can_retry_salvage or turn.ok:
                try:
                    result.update(self._audit(repo, run, item, attempt, clean=completed))
                    if completed:
                        self._verify_result(repo, state, result, reverify, continuation and not findings)
                except BbxError as exc:
                    result["failure"] = exc.to_payload()
                    result["reason"] = exc.code
            self._save(state, run_id, sid, result, finished=True)
            if result["ok"] and auto_stage:
                try:
                    result.update(self.stage(repo, state, run_id, sid))
                except BbxError as exc:
                    result["ok"] = False
                    result["staged"] = False
                    result["reason"] = exc.code
                    result["stage_error"] = exc.to_payload()
            return {"run_id": run_id, "slice_id": sid, **result}

    def _verify_result(self, repo, state, result, reverify, allow_zero_delta):
        if not result["full_commits"] or not (result["delta_commits"] or reverify or allow_zero_delta):
            result["reason"] = "NO_COMMITS"
        elif not result["clean"]:
            result["reason"] = "CLONE_DIRTY"
        else:
            verified = _verify.verify(repo, state, result["pinned_oid"], result["spec"]["verify_cmd"], self.denied_paths)
            result.update(ok=verified["ok"], verify=verified, reason=verified["reason"])

    def stage(self, repo, state, run_id, sid):
        # The caller holds the slice lock. The pending record survives a crash between ref and state writes.
        with state.run_lock(run_id):
            run = state.run(run_id)
            item = item_for(run, sid)
            staged = item["staged_oid"]
            ref = g.staged_ref(run_id, sid)
            if staged is None:
                attempt = latest(item)
                pending = item["pending_stage"]
                if not pending:
                    require_open(run, item)
                    if not attempt or not attempt.get("ok"):
                        raise BbxError("stage", "NO_VERIFIED_ROUND", sid)
                    if attempt["pinned_oid"] != item["head_sha"]:
                        raise BbxError("stage", "NO_VERIFIED_ROUND", sid)
                    if attempt["spec_version"] != item["spec_version"]:
                        raise BbxError("stage", "SPEC_VERSION_CONFLICT", sid)
                    pending = attempt["pinned_oid"]
                wt = Path(item["wt_real"])
                clones.inspect_worker(wt, run_id, sid, self.fence)
                if g.head(wt) != pending or not g.clean(wt, expected=pending, worker=True):
                    raise BbxError("stage", "CLONE_DIRTY_OR_MOVED", str(wt))
                if not item["pending_stage"]:
                    item["pending_stage"] = pending
                    state.save_run(run)
                g.publish_ref(repo, ref, pending)
                item.update(staged_oid=pending, staged_round_id=attempt["round_id"], pending_stage=None)
                state.save_run(run)
                staged = pending
            if run["landed"] is None and g.ref_oid(repo, ref) != staged:
                raise BbxError("stage", "STAGE_SHA_MISMATCH", ref)
            return {"ok": True, "run_id": run_id, "slice_id": sid, "staged": True, "staged_oid": staged,
                    "staged_ref": ref, "round_id": item["staged_round_id"]}
