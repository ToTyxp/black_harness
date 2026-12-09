"""Slice specification, round execution, recovery and staging."""

from collections.abc import Mapping
from dataclasses import asdict
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from contracts.runner_contract import (
    VALID_REASONING_EFFORTS, WORKER_RECEIPT_SCHEMA, TurnRequest, TurnResult, escalate_effort,
)
from contracts.worktree_contract import AUTO_HEALABLE_REASONS, SliceScope, SliceSpec
from vocab import BbxError

from . import _clones as clones, _git as g, _verify
from ._state import sync_directory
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
        for key in ("intent", "verify_cmd", "goal", "objective", "tradeoff_bias"):
            value = raw.get(key, "")
            if not isinstance(value, str):
                raise ValueError(f"{key} must be a string")
            if value or key in ("intent", "verify_cmd"):
                normalized[key] = value.strip()
        effort = raw.get("effort")
        if effort is not None and not isinstance(effort, str):
            raise ValueError("effort must be a reasoning effort")
        if effort := (effort or "").strip():
            if effort not in VALID_REASONING_EFFORTS:
                raise ValueError(f"Invalid reasoning effort: {effort}")
            normalized["effort"] = effort
        for key in ("agy_session_dir", "plan", "prior_review"):
            value = raw.get(key)
            if value is not None:
                if not isinstance(value, str):
                    raise ValueError(f"{key} must be a string")
                if value.strip():
                    normalized[key] = value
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
    return [key for key, supplied in (
        ("intent", value["intent"] or value.get("plan") or value.get("goal")),
        ("verify_cmd", value["verify_cmd"]),
        ("scope", value["scope"]["allowed"]),
    ) if not supplied]


def item_for(run, sid):
    if sid not in run["slices"]:
        raise BbxError("state", "SLICE_NOT_FOUND", sid)
    item = run["slices"][sid]
    if not item["ready"]:
        raise BbxError("state", "SLICE_NOT_READY", sid)
    return item


def require_open(run, item, *, rebase=False):
    if run["landed"] is not None or run["pending_landing"] is not None or run.get("merged_verified_sha"):
        raise BbxError("run", "RUN_CLOSED", run["run_id"])
    if item["slice_id"] in (run.get("partial_landed") or {}).get("slice_heads", {}):
        raise BbxError("run", "SLICE_ALREADY_LANDED", item["slice_id"])
    if not rebase and (item["staged_oid"] or item["pending_stage"]):
        raise BbxError("run", "SLICE_ALREADY_STAGED", item["slice_id"])
    if item["pending_recast"]:
        raise BbxError("run", "RECAST_INTERRUPTED", item["slice_id"])
    if item.get("pending_rebase") and not rebase:
        raise BbxError("run", "REBASE_INTERRUPTED", item["slice_id"])


def slice_base(run, item):
    return item.get("base_sha") or run["base_sha"]


def latest(item):
    return item["rounds"][-1] if item["rounds"] else None


def _round_session(attempt):
    return attempt.get("turn", {}).get("session_id") or attempt.get("session_id")


def _retry_findings(attempt):
    return json.dumps({key: attempt[key] for key in (
        "round_id", "reason", "failure", "verify", "head_sha", "dirty_paths", "dirty_paths_total",
    ) if key in attempt}, ensure_ascii=False)


def _can_continue_work(previous):
    if not _round_session(previous):
        return False
    return previous.get("fence_ok") is True or not (
        previous.get("failure") or previous.get("recovery_error")
        or previous.get("turn", {}).get("phase") == "git_fence" or previous.get("reason") == "GIT_FENCE_DENY"
    )


_PRIMARY_SOURCE_INSTRUCTIONS = (
    "First consult any primary-source files referenced by plan, prior_review, or agy_session_dir "
    "as strictly read-only references; never modify them. "
    "When prior_review is present, resolve all P0/P1 blocking issues in it within scope.allowed. "
    "Use repository-relative context_refs to study the source, design the minimal in-scope implementation "
    "without speculative refactoring, and run focused verification."
)


WORKER_HARNESS_INSTRUCTIONS = (
    "Work inside this isolated slice checkout and follow the repository's own AGENTS.md or CLAUDE.md for domain style.\n"
    f"- {_PRIMARY_SOURCE_INSTRUCTIONS}\n"
    "- Write only within scope.allowed and never modify scope.protected, .git/, or .task-tmp/.\n"
    "- Keep scratch files inside $TMPDIR (never modify .task-tmp/), redirect build outputs to $TMPDIR when supported, and leave no uncommitted or non-ignored files before returning.\n"
    "- Commit logical steps with ./.task-tmp/bbx-step-git add and ./.task-tmp/bbx-step-git commit using '<feat|fix|refactor|test|docs|chore>(<slice_id>): <summary>' followed by 'Intent: ...', 'Approach: ...', and 'Verify: ...' lines (the commit-msg hook stamps BBX round trailers).\n"
    "- Run only focused smoke checks that cover this slice and finish in seconds. Skip full-repo and heavy assembly suites during the round. The host authoritatively runs the frozen verify_cmd against the committed tree in a clean temporary checkout.\n"
    "- If a focused check is blocked by a missing dependency or external environment constraint, stop waiting immediately and set state to 'blocked' with the command and error in summary.\n"
    "- Return only a JSON object matching {\"state\": \"completed\"|\"blocked\"|\"failed\", \"summary\": \"...\", \"assumptions\": [...]}."
)


def _prompt(run, item, attempt, note, findings):
    frozen_spec = attempt["spec"]
    prompt_spec = {
        key: value for key, value in frozen_spec.items()
        if key not in {"instance_id", "contract_version", "gate"}
        and (value or key not in {"acceptance", "disambiguation", "intent"})
    }
    payload = {
        "run_id": run["run_id"], "slice_id": item["slice_id"], "round_id": attempt["round_id"],
        "base_sha": attempt["base_sha"], "expected_head_sha": attempt["expected_head_sha"],
        "spec_version": attempt["spec_version"], **prompt_spec, "findings": findings or "", "note": note,
    }
    if (
        run["goal"]
        and not frozen_spec.get("plan")
        and not frozen_spec.get("goal")
        and run["goal"] != frozen_spec.get("intent")
    ):
        payload["goal"] = run["goal"]
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _turn_data(turn):
    return {"ok": turn.ok, "exit_code": turn.exit_code, "session_id": turn.session_id,
            "worker_state": turn.worker_state, "summary": turn.summary,
            "assumptions": list(turn.assumptions), "phase": turn.phase,
            "reason": turn.reason, "detail": turn.detail,
            "preflight_event_id": turn.preflight_event_id, "metrics": dict(turn.metrics)}


def _export_patch(wt, pending):
    path = wt / ".task-tmp/prior-slice.patch"
    patch = g.output(wt, "diff", "--binary", "--full-index", "--no-ext-diff", "--no-textconv",
                     pending["old_base_sha"], pending["old_head_sha"])
    if path.is_file() and not path.is_symlink() and path.read_bytes() == patch:
        return
    _write_patch(path, patch)


def _write_patch(path, patch):
    with NamedTemporaryFile(dir=path.parent, prefix=".prior-slice-", delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(patch)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temp, path)
            sync_directory(path.parent)
        finally:
            temp.unlink(missing_ok=True)


class SliceRounds:
    def __init__(self, worker_turn, fence):
        self.worker_turn = worker_turn
        self.fence = fence

    def _clean_legacy_recast(self, run, item):
        base = slice_base(run, item)
        if ("recast_after_round_id" in item or not item.get("recasts")
                or item["session_id"] or item["head_sha"] != base):
            return False
        wt = Path(item["wt_real"])
        run_id, sid = run["run_id"], item["slice_id"]
        clones.inspect_worker(wt, run_id, sid, self.fence)
        branch = f"refs/heads/work/{run_id}/{sid}"
        # A rebuilt worker has no round binding until its first dispatch.
        return (g.git(wt, "config", "--local", "--get", "bbx.roundId", check=False).returncode == 1
                and g.line(wt, "symbolic-ref", "--no-recurse", "-q", "HEAD", check=False) == branch
                and g.head(wt) == base and g.clean(wt, expected=base, worker=True))

    def _start(self, repo, state, run_id, sid, expect_round, continuation, reverify, *, resume, fresh,
               work_retry=False):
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
            if interrupted and not (resume or can_reverify or (work_retry and _can_continue_work(previous))):
                raise BbxError("round", "ROUND_INTERRUPTED", previous["round_id"])
        if interrupted:
            self._recover(repo, state, run, item, previous)
        with state.run_lock(run_id):
            run = state.run(run_id)
            item = item_for(run, sid)
            require_open(run, item)
            previous = latest(item)
            work_findings = None
            # Older recast records clear the session without recording the round boundary.
            if (work_retry and previous and previous["round_id"] != item.get("recast_after_round_id")
                    and _round_session(previous) == item["session_id"]):
                if (error := previous.get("recovery_error")) and not self._clean_legacy_recast(run, item):
                    raise BbxError(error["phase"], error["code"], error["error"], details={
                        "round_id": previous["round_id"], "fence_ok": False, "recovery_error": error,
                    })
                if _can_continue_work(previous):
                    resume = True
                    work_findings = _retry_findings(previous)
            base = slice_base(run, item)
            if reverify and not self._candidate(item, base):
                raise BbxError("reverify", "NO_COMPLETED_CANDIDATE", self._reverify_denial(item, base))
            if missing := missing_spec(item["spec"]):
                raise BbxError("spec", "SPEC_INCOMPLETE", ", ".join(missing))
            attempt = {
                "round_id": f"r{number + 1}", "state": "started", "spec_version": item["spec_version"],
                "spec": item["spec"], "expected_head_sha": item["head_sha"], "base_sha": base,
                "dispatch_kind": "reverify" if reverify else "worker",
                "session_id": item["session_id"] if (resume or reverify) and not fresh else None,
            }
            if work_findings is not None:
                attempt["findings"] = work_findings
            item["rounds"].append(attempt)
            state.save_run(run)
        return run, item, attempt

    @staticmethod
    def _last_worker(item):
        return next((row for row in reversed(item["rounds"]) if row.get("dispatch_kind") != "reverify"), None)

    @staticmethod
    def _blocked_reverify_denial(item, base, last_worker):
        if item["head_sha"] == base:
            return "HEAD is at the slice base."
        if last_worker is None:
            return "No worker round has run."
        turn = last_worker.get("turn", {})
        if turn.get("worker_state") != "blocked" or turn.get("ok") is not True:
            return "The latest worker round has no successful blocked receipt."
        if ((last_worker.get("base_sha") or base) != base or last_worker.get("pinned_oid") != item["head_sha"]
                or last_worker.get("fence_ok") is not True):
            return "The latest blocked round has no audited commit at this base and HEAD."
        current, frozen = item["spec"], last_worker["spec"]
        if any(current.get(key) != frozen.get(key) for key in ("intent", "acceptance", "scope")):
            return "The intent, acceptance criteria, or scope differs from the latest blocked round."
        if current["verify_cmd"] == frozen["verify_cmd"]:
            return "verify_cmd is unchanged from the latest blocked round."
        return None

    def _candidate(self, item, base):
        last_worker = self._last_worker(item)
        if last_worker and last_worker.get("turn", {}).get("worker_state") == "blocked":
            return self._blocked_reverify_denial(item, base, last_worker) is None
        head = item["head_sha"]
        if head == base:
            return False
        return any(row.get("dispatch_kind") != "reverify" and (row.get("base_sha") or base) == base
                   and row.get("pinned_oid") == head and row.get("fence_ok")
                   and row.get("turn", {}).get("worker_state") == "completed"
                   and row["turn"]["ok"] for row in item["rounds"])

    def _reverify_denial(self, item, base):
        last_worker = self._last_worker(item)
        round_id = last_worker["round_id"] if last_worker else "none"
        worker_state = (last_worker or {}).get("turn", {}).get("worker_state") or "none"
        why = self._blocked_reverify_denial(item, base, last_worker)
        return (f"Slice {item['slice_id']} at head_sha {item['head_sha']} "
                f"(latest worker round {round_id}, worker_state={worker_state}). {why} "
                "Use bbx update-spec to fix verify_cmd for an audited blocked commit, "
                "or use bbx run to dispatch a worker for the current specification.")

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
                item["session_id"] = _round_session(attempt)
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

    def _rebase(self, repo, state, run_id, sid, expect_round, continuation):
        with state.run_lock(run_id):
            run = state.run(run_id)
            item = item_for(run, sid)
            require_open(run, item, rebase=True)
            number = len(item["rounds"])
            if expect_round is not None and expect_round != (number or None):
                raise BbxError("round", "ROUND_CONFLICT", f"Expected {expect_round}, found {number or None}")
            if continuation and not number:
                raise BbxError("round", "NO_ROUND_TO_CONTINUE", sid)
            if missing := missing_spec(item["spec"]):
                raise BbxError("spec", "SPEC_INCOMPLETE", ", ".join(missing))
            wt = Path(item["wt_real"])
            store = clones.inspect_worker(wt, run_id, sid, self.fence)
            ref = g.staged_ref(run_id, sid)
            pending = item.get("pending_rebase")
            if not pending:
                target = g.ref_oid(repo, run["target_ref"])
                base = slice_base(run, item)
                if not target or not g.ancestor(repo, run["base_sha"], target):
                    raise BbxError("rebase", "INVALID_REBASE_TARGET", run["target_ref"])
                if target == base:
                    raise BbxError("rebase", "REBASE_TARGET_UNCHANGED", target)
                old_head = g.head(wt)
                clones.chain(wt, base, old_head)
                pending = {"old_base_sha": base, "old_head_sha": old_head, "target_tip": target,
                           "session_id": item["session_id"], "patch_exported": False}
                item["pending_rebase"] = pending
                state.save_run(run)
            if not pending["patch_exported"] and pending["old_head_sha"] != pending["old_base_sha"]:
                _export_patch(wt, pending)
                pending["patch_exported"] = True
                state.save_run(run)
            if oid := g.ref_oid(repo, ref):
                g.git(repo, "update-ref", "--no-deref", "-d", ref, oid)
            item.update(staged_oid=None, staged_round_id=None, pending_stage=None)
            target = pending["target_tip"]
            g.git(store, "-c", "fetch.writeCommitGraph=false", "fetch", "--quiet", "--no-tags",
                  "--no-write-fetch-head", "--no-auto-gc", "--", str(repo), target)
            clones.inspect_worker(wt, run_id, sid, self.fence)
            head = g.head(wt)
            if not pending.get("reset_started"):
                pending["reset_started"] = True
                state.save_run(run)
                reset = True
            else:
                # A head past the pinned target can contain commits from the interrupted checkout.
                reset = head == pending["old_head_sha"]
                if not reset and not g.ancestor(wt, target, head):
                    raise BbxError("rebase", "REBASE_HEAD_CONFLICT", head)
            if reset:
                g.git(wt, "clean", "-ffdx", "-e", "/.task-tmp/", "--", ".")
                g.git(wt, "checkout", "-f", "-B", f"work/{run_id}/{sid}", target)
                head = target
            previous = latest(item)
            if previous and previous["state"] == "started":
                previous.update(state="finished", ok=False, reason="SLICE_REBASED")
            item.update(base_sha=target, head_sha=head, pending_rebase=None, session_id=pending["session_id"])
            state.save_run(run)
            note = f"Target rebased from {pending['old_base_sha']} to {target}. Review the new base."
            if pending["patch_exported"]:
                note += " Review .task-tmp/prior-slice.patch and reapply the portions still needed."
            return note

    def run(self, repo, state, run_id, sid, *, model, effort, auto_stage, continuation, reverify, expect_round,
            note, findings, max_attempts=1, fresh_session=False, rebase_target=False, work_retry=False):
        if type(max_attempts) is not int or max_attempts < 1:
            raise BbxError("run", "INVALID_MAX_ATTEMPTS", "Expected a positive integer")
        with state.slice_lock(run_id, sid):
            with state.run_lock(run_id):
                item = item_for(state.run(run_id), sid)
                if reverify and auto_stage and (pending := item.get("pending_stage")) and not item.get("staged_oid"):
                    attempt = latest(item)
                    if expect_round is not None:
                        number = len(item["rounds"]) or None
                        if expect_round != number:
                            raise BbxError("round", "ROUND_CONFLICT", f"Expected {expect_round}, found {number}")
                        if attempt.get("round_id") != f"r{number}" or attempt.get("pinned_oid") != pending:
                            raise BbxError("round", "ROUND_CONFLICT", f"Pending stage does not match r{number}")
                    staged = self.stage(repo, state, run_id, sid, cleanup=False)
                    return {**attempt, **staged, "resumed_pending_stage": True}
            if rebase_target:
                rebase_note = self._rebase(repo, state, run_id, sid, expect_round, continuation)
                note = "\n".join(filter(None, (note, rebase_note)))
            resume = bool(continuation or findings or rebase_target)
            run, item, attempt = self._start(repo, state, run_id, sid, expect_round, continuation, reverify,
                                             resume=resume, fresh=fresh_session, work_retry=work_retry)
            attempt["note"] = note
            resume = resume or "findings" in attempt
            attempt.setdefault("findings", findings)
            effective_effort = effort or attempt["spec"].get("effort")
            result = self._run_attempt(repo, state, run, item, attempt, model, effective_effort, reverify, resume)
            timed_out = result["turn"]["exit_code"] == 124 or result["reason"] == "turn_timeout"
            if timed_out:
                healable = (result["fence_ok"] is True and _round_session(result)
                            and (result["delta_commits"] or result.get("dirty_paths")))
            else:
                healable = result["reason"] in AUTO_HEALABLE_REASONS
            if max_attempts >= 2 and not reverify and not result["ok"] and healable:
                first = result
                run, item, attempt = self._start(repo, state, run_id, sid, len(item["rounds"]), timed_out, False,
                                                 resume=True, fresh=fresh_session and not timed_out)
                attempt.update(note=note, findings=_retry_findings(first),
                               auto_heal_from=first["round_id"])
                effective_effort = escalate_effort(first["turn"]["metrics"].get("effort") or effective_effort)
                result = self._run_attempt(repo, state, run, item, attempt, model, effective_effort, False, True)
            return self._receipt(repo, state, run_id, sid, result, auto_stage)

    def _turn(self, repo, wt, run, item, attempt, model, effort):
        clones.configure_round(wt, run["run_id"], item["slice_id"], attempt["round_id"],
                               attempt["spec"]["scope"], self.fence)
        request = TurnRequest(
            cwd=str(wt), repo=str(repo), prompt=_prompt(run, item, attempt, attempt["note"], attempt["findings"]),
            sandbox="worktree", model=model, effort=effort, instructions=WORKER_HARNESS_INSTRUCTIONS,
            output_schema=WORKER_RECEIPT_SCHEMA, session_id=attempt["session_id"],
        )
        try:
            return self.worker_turn(request)
        except Exception as exc:
            return TurnResult(False, 75, session_id=request.session_id, reason="TURN_INTERRUPTED",
                              detail=str(exc), can_retry_salvage=True)

    def _run_attempt(self, repo, state, run, item, attempt, model, effort, reverify, resume):
        wt = Path(item["wt_real"])
        if reverify:
            turn = TurnResult(True, 0, session_id=attempt["session_id"], worker_state="completed")
        else:
            turn = self._turn(repo, wt, run, item, attempt, model, effort)
        attempt["turn"] = _turn_data(turn)
        self._save(state, run["run_id"], item["slice_id"], attempt, finished=False)
        result = self._evaluate(repo, run, item, attempt, turn, allow_zero_delta=reverify or resume)
        if "auto_heal_from" in attempt:
            result["auto_healed"] = result["ok"]
        self._save(state, run["run_id"], item["slice_id"], result, finished=True)
        return result

    def _evaluate(self, repo, run, item, attempt, turn, *, allow_zero_delta=False):
        result = {**attempt, "turn": _turn_data(turn), "state": "finished", "ok": False, "staged": False,
                  "worker_state": turn.worker_state, "head_sha": item["head_sha"], "fence_ok": False}
        completed = turn.ok and turn.worker_state == "completed"
        if not completed:
            result["reason"] = turn.reason or "WORKER_NOT_COMPLETED"
        if completed or turn.can_retry_salvage or turn.ok:
            try:
                result.update(self._audit(repo, run, item, attempt,
                                          clean=completed or turn.exit_code == 124 or turn.reason == "turn_timeout"))
                if completed:
                    head = item["head_sha"]
                    prior = next((row for row in reversed(item["rounds"])
                                  if row.get("pinned_oid") == head and row.get("full_commits")
                                  and (row.get("base_sha") or attempt["base_sha"]) == attempt["base_sha"]), None)
                    unverified = prior is not None and (not prior.get("ok")
                                                        or prior["spec_version"] != attempt["spec_version"])
                    self._verify_result(repo, result, allow_zero_delta or unverified)
            except BbxError as exc:
                result.update(failure=exc.to_payload(), reason=exc.code)
        return result

    def _verify_result(self, repo, result, allow_zero_delta):
        if not result["full_commits"] or not (result["delta_commits"] or allow_zero_delta):
            result["reason"] = "NO_COMMITS"
        elif not result["clean"]:
            result["reason"] = "CLONE_DIRTY"
        else:
            verified = _verify.verify(repo, result["pinned_oid"], result["spec"]["verify_cmd"])
            result.update(ok=verified["ok"], verify=verified, reason=verified["reason"])

    def _receipt(self, repo, state, run_id, sid, result, auto_stage):
        if result["ok"] and auto_stage:
            try:
                result = {**result, **self.stage(repo, state, run_id, sid)}
            except BbxError as exc:
                result = {**result, "ok": False, "staged": False, "reason": exc.code, "stage_error": exc.to_payload()}
        return {"run_id": run_id, "slice_id": sid, **result}

    def stage(self, repo, state, run_id, sid, *, cleanup=False):
        # The caller holds the slice lock. The pending record survives a crash between ref and state writes.
        with state.run_lock(run_id):
            run = state.run(run_id)
            item = item_for(run, sid)
            if item.get("pending_rebase"):
                raise BbxError("stage", "REBASE_INTERRUPTED", sid)
            staged = item["staged_oid"]
            ref = g.staged_ref(run_id, sid)
            if staged is None:
                if run["landed"] or run["pending_landing"] or run.get("merged_verified_sha"):
                    raise BbxError("stage", "RUN_CLOSED", run_id)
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
            result = {"ok": True, "run_id": run_id, "slice_id": sid, "staged": True, "staged_oid": staged,
                      "staged_ref": ref, "round_id": item["staged_round_id"]}
        if cleanup and (warning := clones.cleanup_staged_worker(item, run_id, sid, self.fence)):
            result["warnings"] = [warning]
        return result
