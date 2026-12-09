#!/usr/bin/env python3
"""Orchestrate a frozen BBX delivery branch through the public CLI."""

from argparse import ArgumentParser
from dataclasses import dataclass
from enum import Enum, auto
from fnmatch import fnmatchcase
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from unicodedata import normalize


MAIN = "refs/heads/main"
SLICE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
COMMIT_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
RECOVERY_LIMIT = 3
ISSUE_REPAIR_LIMIT = 2
GATE_REPAIR_LIMIT = 4
REVIEW_LIMIT = 12


class Status(Enum):
    SUCCESS = auto()
    FAILURE = auto()
    RETRY = auto()


def Sequence(*nodes):
    for node in nodes:
        if (status := node()) is not Status.SUCCESS:
            return status
    return Status.SUCCESS


def Fallback(*nodes):
    for node in nodes:
        if (status := node()) is not Status.FAILURE:
            return status
    return Status.FAILURE


def Retry(node, limit):
    for _ in range(limit):
        if (status := node()) is not Status.RETRY:
            return status
    return Status.FAILURE


class Handoff(Exception):
    def __init__(self, reason, detail="", **evidence):
        self.payload = {"reason": reason, "detail": detail, **evidence}
        super().__init__(reason)


def timed(kind, label, started, **fields):
    print(f"[{kind}] {label} {monotonic() - started:.3f}s "
          f"{json.dumps(fields, ensure_ascii=True)}", file=sys.stderr)


def step(name, node):
    def run():
        started = monotonic()
        try:
            status = node()
        except Handoff as exc:
            timed("DET", name, started, reason=exc.payload["reason"])
            raise
        timed("DET", name, started, status=status.name)
        return status
    return run


@dataclass(frozen=True)
class Receipt:
    exit_code: int | None
    payload: dict
    problem: str = ""
    output: str = ""
    stderr: str = ""

    @property
    def ok(self):
        return not self.problem and self.exit_code == 0 and self.payload.get("ok") is True

    @property
    def reason(self):
        return self.problem or self.payload.get("code") or self.payload.get("reason") or "BBX_FAILED"

    def evidence(self):
        return {"exit_code": self.exit_code, "receipt": self.payload,
                **({"stdout": self.output} if self.output else {}),
                **({"stderr": self.stderr} if self.stderr else {})}

    def require(self):
        if not self.ok:
            raise Handoff(self.reason, bbx=self.evidence())
        return self.payload


def output_text(output):
    return output.decode(errors="replace") if isinstance(output, bytes) else output or ""


class BbxCliAdapter:
    def __init__(self, binary, repo, timeout):
        self.binary = str(Path(binary).expanduser().absolute())
        self.repo = repo
        self.timeout = timeout

    @staticmethod
    def decode(output):
        try:
            payload = json.loads(output.rstrip().rsplit("\n", 1)[-1])
            return payload if isinstance(payload, dict) else None
        except (ValueError, RecursionError):
            return None

    def call(self, command, *args):
        started = monotonic()
        try:
            result = subprocess.run(
                [self.binary, command, str(self.repo), *args],
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=self.timeout,
            )
            payload = self.decode(result.stdout)
            valid = payload is not None and type(payload.get("ok")) is bool
            receipt = Receipt(result.returncode, payload or {},
                              "" if valid else "INVALID_BBX_RECEIPT",
                              "" if valid else result.stdout, result.stderr)
        except subprocess.TimeoutExpired as exc:
            output = output_text(exc.stdout)
            receipt = Receipt(None, self.decode(output) or {}, "BBX_TIMEOUT", output, output_text(exc.stderr))
        except OSError as exc:
            receipt = Receipt(None, {}, "BBX_EXEC_FAILED", stderr=str(exc))
        kind = "LLM" if command in {"exec", "work", "run", "review"} else "DET"
        keys = ("run_id", "slice_id", "round_id", "head_sha", "repo_head_sha", "verdict",
                "partial", "advanced", "pending_slices", "conflicted_slices")
        timed(kind, f"bbx {command}", started, exit_code=receipt.exit_code,
              reason=None if receipt.ok else receipt.reason,
              **{key: receipt.payload[key] for key in keys if key in receipt.payload})
        return receipt

    def git(self, cwd, *args, allowed=(0,)):
        started = monotonic()
        try:
            result = subprocess.run(
                ["git", "-C", str(cwd), *args], stdin=subprocess.DEVNULL,
                capture_output=True, timeout=self.timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Handoff("GIT_FAILED", str(exc)) from exc
        timed("DET", f"git {args[0]}", started, exit_code=result.returncode)
        if result.returncode not in allowed:
            raise Handoff("GIT_FAILED", os.fsdecode(result.stderr), command=list(args),
                          exit_code=result.returncode)
        return result


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def commit_oid(value):
    return isinstance(value, str) and COMMIT_OID.fullmatch(value) is not None


def valid_scope_path(pattern):
    if not nonempty(pattern):
        return False
    path = pattern.strip().rstrip("/")
    return (not path.startswith("~") and "\0" not in path and "\\" not in path
            and all(part not in {"", ".", ".."} for part in path.split("/")))


# Shape used by the read-only planner. The runtime still validates verifier commands.
PATHS_SCHEMA = {"type": "array", "items": {"type": "string"}}
SLICE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["slice_id", "intent", "verify_cmd", "scope"],
    "properties": {
        "slice_id": {"type": "string"}, "intent": {"type": "string"},
        "verify_cmd": {"type": "string"},
        "scope": {
            "type": "object", "additionalProperties": False, "required": ["allowed", "protected"],
            "properties": {"allowed": PATHS_SCHEMA, "protected": PATHS_SCHEMA},
        },
    },
}
PLAN_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["slices"],
    "properties": {"slices": {"type": "array", "items": SLICE_SCHEMA}},
}


def validate_slices(rows):
    if not isinstance(rows, list) or not rows:
        raise Handoff("INVALID_SLICES", "Expected a nonempty slice array")
    normalized = []
    ids = set()
    for row in rows:
        sid = row.get("slice_id") if isinstance(row, dict) else None
        if (not isinstance(sid, str) or not SLICE_ID.fullmatch(sid)
                or ".." in sid or sid.endswith(".lock") or sid.casefold() in ids):
            raise Handoff("INVALID_SLICES", f"Invalid or duplicate slice_id {sid!r}")
        ids.add(sid.casefold())
        if "spec" in row and row.keys() != {"slice_id", "spec"}:
            raise Handoff("INVALID_SLICES", f"Ambiguous spec for {sid}")
        spec = row.get("spec", {key: value for key, value in row.items() if key != "slice_id"})
        if not isinstance(spec, dict):
            raise Handoff("INVALID_SLICES", f"Invalid spec for {sid}")
        scope = spec.get("scope")
        if (not isinstance(scope, dict) or scope.keys() - {"allowed", "protected"}
                or not scope.get("allowed") or not nonempty(spec.get("verify_cmd"))
                or "\0" in spec["verify_cmd"]
                or any(not isinstance(paths, list) or not all(map(valid_scope_path, paths))
                       for paths in scope.values())):
            raise Handoff("INVALID_SLICES", f"Invalid scope or verify_cmd for {sid}")
        normalized.append({"slice_id": sid, "spec": spec})
    return normalized


def path_matches(path, pattern):
    parts = normalize("NFD", path).casefold().split("/")
    pattern = pattern.strip()
    if pattern.endswith("/"):
        pattern = pattern.rstrip("/") + "/**"
    offsets = {0}
    for component in normalize("NFD", pattern).casefold().split("/"):
        if component == "**":
            offsets = set(range(min(offsets), len(parts) + 1))
        else:
            offsets = {offset + 1 for offset in offsets if offset < len(parts)
                       and (parts[offset] == component or fnmatchcase(parts[offset], component))}
        if not offsets:
            return False
    return len(parts) in offsets


def allowed_path(path, pattern):
    # OCC limits glob matching for root files to the universal pattern.
    pattern = pattern.strip()
    return (pattern == "**" or normalize("NFD", path).casefold() == normalize("NFD", pattern).casefold()
            or "/" in path and path_matches(path, pattern))


def gate_diagnostic(gate):
    output = gate.get("output_tail")
    if not isinstance(output, str):
        return ""
    output = re.sub(r"\x1b\[[0-9;]*m", "", output)
    return re.sub(r"""(?<![\w./-])(?:/[^\s"']*/bbx-cow-[^/\s]+/work/|\./)""", "", output)


def gate_signature(gate):
    diagnostic = re.sub(r"(?m) in \d+(?:\.\d+)?s(?=[ \t=]*$)", "", gate_diagnostic(gate))
    return json.dumps([gate.get(key) for key in ("command", "exit_code", "reason", "vacuous")] + [diagnostic],
                      sort_keys=True)


def complete_landing(land, slice_ids):
    return (isinstance(land, dict) and land.get("advanced") is True
            and land.get("partial") is False and land.get("pending_slices") == []
            and land.get("conflicted_slices") == [] and commit_oid(land.get("landed_oid"))
            and isinstance(land.get("slice_heads"), dict) and land["slice_heads"].keys() == set(slice_ids))


class SquadExperiment:
    def __init__(self, cli, branch, child_wt, slices):
        self.cli = cli
        self.branch = branch
        self.target = f"refs/heads/{branch}"
        self.child = child_wt
        self.slices_input = slices
        self.initial_branch = {}
        self.slices = []
        self.batches = {}
        self.expected_head = None
        self.review = {}
        self.issue_repairs = 0
        self.gate_repairs = 0
        self.last_gate_failure = None

    def branch_status(self):
        receipt = self.cli.call("status")
        rows = receipt.require().get("branches")
        row = next((row for row in rows if isinstance(row, dict) and row.get("target_ref") == self.target),
                   None) if isinstance(rows, list) else None
        if row is None:
            raise Handoff("BRANCH_NOT_READY", self.branch, bbx=receipt.evidence())
        if self.initial_branch and any(row.get(key) != self.initial_branch.get(key)
                                      for key in ("instance_id", "contract_version")):
            raise Handoff("BRANCH_CONTRACT_CHANGED", self.branch, bbx=receipt.evidence())
        return row

    def git_text(self, cwd, *args):
        return os.fsdecode(self.cli.git(cwd, *args).stdout)

    def oid(self, cwd, ref):
        return self.git_text(cwd, "rev-parse", "--verify", ref).strip()

    def ancestor(self, older, newer):
        return self.cli.git(self.child, "merge-base", "--is-ancestor", older, newer,
                            allowed=(0, 1)).returncode == 0

    def merging(self):
        return self.cli.git(self.child, "rev-parse", "-q", "--verify", "MERGE_HEAD",
                            allowed=(0, 1)).returncode == 0

    def clean_head(self):
        entries = self.git_text(self.child, "ls-files", "-v", "-z").split("\0")
        if (self.git_text(self.child, "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none")
                or any(entry.startswith("S ") or entry[:1].islower() for entry in entries)
                or self.merging()):
            raise Handoff("DIRTY_CHILD_WORKTREE", str(self.child))
        head = self.oid(self.child, "HEAD")
        if (self.git_text(self.child, "symbolic-ref", "-q", "HEAD").strip() != self.target
                or head != self.oid(self.cli.repo, self.target)):
            raise Handoff("CHILD_HEAD_MISMATCH", str(self.child))
        return head

    def ensure_branch_ready(self):
        # BBX's configured flag can also mean that only protection paths were set.
        row = self.branch_status()
        if (row.get("configured") is not True or not (nonempty(row.get("goal")) or nonempty(row.get("plan")))
                or not nonempty(row.get("gate")) or not nonempty(row.get("instance_id"))
                or type(row.get("contract_version")) is not int or row["contract_version"] < 1
                or not isinstance(row.get("protect"), list) or not all(map(valid_scope_path, row["protect"]))):
            raise Handoff("BRANCH_NOT_READY", self.branch, branch_status=row)
        paths = []
        records = self.git_text(self.cli.repo, "worktree", "list", "--porcelain", "-z")
        for record in records.split("\0\0"):
            fields = record.split("\0")
            if fields[0].startswith("worktree ") and f"branch {self.target}" in fields:
                paths.append(Path(fields[0].removeprefix("worktree ")).resolve())
        if len(paths) != 1 or (self.child is not None and self.child != paths[0]):
            raise Handoff("CHILD_WORKTREE_REQUIRED", self.branch)
        self.child = paths[0]
        self.initial_branch = row
        self.expected_head = self.clean_head()
        if self.expected_head != row.get("head_sha"):
            raise Handoff("STALE_BRANCH_STATUS", self.branch, branch_status=row)
        return Status.SUCCESS

    def plan_slices(self):
        if self.slices_input is not None:
            raw = self.slices_input
            try:
                if not raw.lstrip().startswith("["):
                    raw = Path(raw).expanduser().read_text(encoding="utf-8")
                rows = json.loads(raw)
            except (OSError, ValueError, RecursionError) as exc:
                raise Handoff("INVALID_SLICES", str(exc)) from exc
            self.slices = validate_slices(rows)
            return Status.SUCCESS

        contract = {key: self.initial_branch.get(key) for key in ("plan", "goal", "gate", "protect")}
        prompt = ("Read the frozen objective and repository. Propose a nonempty set of independent "
                  "implementation slices with unique IDs, precise repository-relative scopes and focused "
                  f"verify_cmd values. Do not edit files. Contract: {json.dumps(contract)}")
        with TemporaryDirectory(prefix="bbx-bt-plan-") as tmp:
            schema = Path(tmp) / "slices.json"
            schema.write_text(json.dumps(PLAN_SCHEMA), encoding="utf-8")
            receipt = self.cli.call("exec", "--sandbox", "readonly", "--prompt-text", prompt,
                                    "--schema", str(schema))
        payload = receipt.require()
        if payload.get("repo_head_sha") != self.oid(self.cli.repo, "HEAD"):
            raise Handoff("STALE_PLAN_RECEIPT", bbx=receipt.evidence())
        try:
            decoded = json.loads(payload.get("raw_text") or payload.get("summary") or "")
        except (TypeError, ValueError, RecursionError) as exc:
            raise Handoff("INVALID_SLICES", str(exc), bbx=receipt.evidence()) from exc
        try:
            self.slices = validate_slices(decoded.get("slices") if isinstance(decoded, dict) else decoded)
        except Handoff as exc:
            exc.payload["bbx"] = receipt.evidence()
            raise
        return Status.SUCCESS

    def run_status(self, run_id, ids, base):
        receipt = self.cli.call("status", run_id)
        run = receipt.require().get("run")
        if (not isinstance(run, dict) or run.get("run_id") != run_id or run.get("target_ref") != self.target
                or run.get("instance_id") != self.initial_branch["instance_id"]
                or run.get("contract_version") != self.initial_branch["contract_version"]
                or run.get("child_wt") != str(self.child) or run.get("base_sha") != base
                or run.get("planned_slices") != ids or not isinstance(run.get("slices"), dict)
                or run["slices"].keys() != set(ids) or run.get("merged_verified_sha")
                or any(not isinstance(item, dict) for item in run["slices"].values())):
            raise Handoff("UNEXPECTED_RUN_STATUS", run_id, bbx=receipt.evidence())
        return run

    def land(self, run_id):
        receipt = self.cli.call("land-batch", run_id, "--handoff")
        land = receipt.require()
        if land.get("run_id") != run_id or land.get("target_ref") != self.target:
            raise Handoff("UNEXPECTED_LANDING", run_id, bbx=receipt.evidence())
        return land

    def recover_slices(self, run_id, run, conflict_ids, results, timeouts, *, start_unrun):
        landed = (run.get("partial_landed") or {}).get("slice_heads", {})
        for sid in run["planned_slices"]:
            item = run["slices"][sid]
            if sid in landed or not item.get("ready"):
                continue
            rounds = item.get("rounds") or []
            latest = rounds[-1] if rounds else {}
            expected = ("--expect-round", str(len(rounds))) if rounds else ()
            worker = results.get(sid, {})
            turn = latest.get("turn") or (
                worker.get("turn") if worker.get("round_id") == latest.get("round_id") else None
            ) or {}
            if not item.get("staged_oid") and not item.get("pending_rebase"):
                # OCC persists verification before it records pending_stage.
                if item.get("pending_stage") or (latest.get("state") == "finished" and latest.get("ok") is True):
                    self.cli.call("reverify", run_id, sid, "--auto-stage", *expected).require()
                elif not rounds and start_unrun:
                    self.cli.call("run", run_id, sid, "--auto-stage").require()
                elif rounds and (latest.get("state") == "started" or turn.get("exit_code") == 124
                                 or latest.get("reason") == "ROUND_INTERRUPTED"):
                    receipt = self.cli.call("run", run_id, sid, "--continue", *expected, "--auto-stage")
                    retry_turn = receipt.payload.get("turn")
                    if (not receipt.problem and receipt.exit_code == 1 and receipt.payload.get("ok") is False
                            and not (receipt.payload.get("code") or receipt.payload.get("failure"))
                            and isinstance(retry_turn, dict) and retry_turn.get("exit_code") == 124):
                        # OCC recorded the timed-out round. Finish this pass before reading the new round.
                        timeouts[sid] = receipt.evidence()
                    else:
                        receipt.require()

        for sid in run["planned_slices"]:
            item = run["slices"][sid]
            if sid not in landed and (sid in conflict_ids or item.get("pending_rebase")):
                current = self.clean_head()
                base = item.get("base_sha") or run["base_sha"]
                if commit_oid(base) and current != base and self.ancestor(base, current):
                    expected = ("--expect-round", str(len(item["rounds"]))) if item["rounds"] else ()
                    self.cli.call("run", run_id, sid, "--rebase-target", "--auto-stage", *expected).require()

    def dispatch_and_recover(self, slices, *, allow_no_commits=False):
        self.branch_status()
        base = self.clean_head()
        if base != self.expected_head:
            raise Handoff("UNEXPECTED_BRANCH_HEAD", self.branch)
        dispatch_key = [self.initial_branch["instance_id"], self.initial_branch["contract_version"],
                        self.target, self.expected_head, len(self.batches), slices]
        digest = sha256(json.dumps(dispatch_key, sort_keys=True).encode()).hexdigest()
        run_id = "bt-" + digest[:32]
        self.batches[run_id] = None
        ids = [row["slice_id"] for row in slices]
        work = self.cli.call("work", "--branch", self.branch, "--run-id", run_id,
                             "--slices", json.dumps(slices))
        payload = work.payload
        land = payload.get("land") if work.ok else payload.get("handoff")
        rows = payload.get("results")
        results = {row["slice_id"]: row for row in rows
                   if isinstance(row, dict) and isinstance(row.get("slice_id"), str)} if isinstance(rows, list) else {}
        timeouts = {}

        def skip_no_commits():
            if not allow_no_commits or work.ok or work.problem or len(ids) != 1:
                return False
            sid = ids[0]
            if results.get(sid, {}).get("reason") != "NO_COMMITS":
                return False
            # NO_COMMITS can also describe an existing candidate with no new commits.
            run = self.run_status(run_id, ids, base)
            item = run["slices"][sid]
            rounds = item.get("rounds") or []
            return (not any(run.get(key) for key in ("landed", "partial_landed", "pending_landing"))
                    and not any(item.get(key) for key in ("staged_oid", "pending_stage", "pending_rebase",
                                                         "pending_recast"))
                    and rounds and rounds[-1].get("state") == "finished"
                    and rounds[-1].get("reason") == "NO_COMMITS" and rounds[-1].get("full_commits") == []
                    and rounds[-1].get("clean") is True and item.get("head_sha") == base
                    and self.clean_head() == base)

        def accept_work():
            if not work.ok or not complete_landing(land, ids):
                return Status.FAILURE
            if (payload.get("run_id") != run_id or payload.get("target_ref") != self.target
                    or payload.get("base_sha") != base
                    or payload.get("child_wt") != str(self.child) or land.get("target_ref") != self.target
                    or payload.get("head_sha") != land["landed_oid"]):
                raise Handoff("UNEXPECTED_WORK_RECEIPT", run_id)
            return Status.SUCCESS

        def recover():
            nonlocal land
            run = self.run_status(run_id, ids, base)
            if run.get("pending_landing"):
                land = self.land(run_id)
                run = self.run_status(run_id, ids, base)
                if run.get("pending_landing"):
                    return Status.RETRY
            if run.get("landed"):
                land = run["landed"]
                return Status.SUCCESS if complete_landing(land, ids) else Status.FAILURE
            prior_land = land if isinstance(land, dict) else run.get("partial_landed") or {}
            self.recover_slices(run_id, run, prior_land.get("conflicted_slices") or [], results, timeouts,
                                start_unrun=work.problem == "BBX_TIMEOUT")
            land = self.land(run_id)
            return Status.SUCCESS if complete_landing(land, ids) else Status.RETRY

        try:
            if work.problem == "BBX_EXEC_FAILED":
                work.require()
            if skip_no_commits():
                del self.batches[run_id]
                return Status.FAILURE
            if Fallback(accept_work, lambda: Retry(recover, RECOVERY_LIMIT)) is not Status.SUCCESS:
                raise Handoff("BATCH_INCOMPLETE", run_id, landing=land)
            head = self.clean_head()
            if head != land["landed_oid"]:
                raise Handoff("STALE_LANDING_RECEIPT", run_id, head_sha=head, landing=land)
        except Handoff as exc:
            exc.payload["work"] = work.evidence()
            if timeouts:
                exc.payload["recovery_timeouts"] = timeouts
            raise
        self.batches[run_id] = land
        self.expected_head = head
        return Status.SUCCESS

    def sync_main(self, head, main):
        if self.ancestor(main, head):
            return
        fork = self.git_text(self.child, "merge-base", head, main).strip()
        paths = self.git_text(self.child, "diff", "--name-only", "--no-renames", "-z", fork, main, "--")
        protected = self.initial_branch["protect"]
        hits = [path for path in paths.split("\0") if path and any(path_matches(path, p) for p in protected)]
        if hits:
            raise Handoff("PROTECTED_MAIN_DRIFT", paths=hits, main_base_sha=main)
        if self.clean_head() != head or self.oid(self.cli.repo, MAIN) != main:
            raise Handoff("MAIN_SYNC_RACE", self.branch)
        # Merge the same main commit whose changed paths were checked.
        result = self.cli.git(self.child, "merge", "--no-edit", "--no-autostash", main,
                              allowed=(0, 1, 2, 128))
        if result.returncode:
            if self.merging():
                self.cli.git(self.child, "merge", "--abort")
            raise Handoff("MAIN_MERGE_FAILED", os.fsdecode(result.stdout + result.stderr),
                          main_base_sha=main, exit_code=result.returncode)
        merged = self.clean_head()
        if not self.ancestor(head, merged) or not self.ancestor(main, merged):
            raise Handoff("UNEXPECTED_SYNC_HEAD", merged)
        self.expected_head = merged

    def review_report(self):
        try:
            path = self.review.get("out_path")
            raw = Path(path).read_text(encoding="utf-8") if nonempty(path) else self.review.get("summary", "")
            report = json.loads(raw)
        except (OSError, ValueError, TypeError, RecursionError):
            return {}
        return report if isinstance(report, dict) else {}

    def repair(self, reason, evidence, rows, *, allow_no_commits=False):
        no_change = "If there is no in-scope fix, leave the checkout clean without a commit. " if allow_no_commits else ""
        slices = [
            {**row, "spec": {**row["spec"], "intent": (
                f"Fix {reason} within this slice's scope and verify the fix. "
                f"{no_change}"
                f"Original slice intent: {row['spec'].get('intent', '')}. "
                f"Review evidence: {json.dumps(evidence, ensure_ascii=True)}"
            )}}
            for row in rows
        ]
        status = self.dispatch_and_recover(slices, allow_no_commits=allow_no_commits)
        return Status.RETRY if status is Status.SUCCESS else status

    def slice_can_write(self, row, path):
        scope = row["spec"]["scope"]
        protected = [*self.initial_branch["protect"], *scope.get("protected", [])]
        parts = normalize("NFD", path).casefold().split("/")
        return (".git" not in parts and parts[0] != ".task-tmp"
                and any(allowed_path(path, pattern) for pattern in scope["allowed"])
                and not any(path_matches(path, pattern) for pattern in protected))

    def gate_repair_groups(self, gate):
        diagnostic = gate_diagnostic(gate)
        paths = self.git_text(self.child, "ls-files", "-z").split("\0")
        mentioned = [path for path in paths if path
                     and re.search(r"(?<![\w./-])" + re.escape(path) + r"(?![\w./-])", diagnostic)]
        affected, remaining = [], []
        for row in self.slices:
            if any(self.slice_can_write(row, path) for path in mentioned):
                affected.append(row)
            else:
                remaining.append(row)
        return tuple(group for group in (affected, remaining) if group)

    def review_once(self):
        head = self.clean_head()
        if head != self.expected_head:
            raise Handoff("UNEXPECTED_BRANCH_HEAD", self.branch, head_sha=head)
        receipt = self.cli.call("review", "--branch", self.branch)
        review = receipt.payload
        self.review = review
        gate = review.get("gate_result")
        gate_failed = not receipt.ok and review.get("reason") == "REVIEW_GATE_FAILED" and isinstance(gate, dict)
        if not gate_failed:
            receipt.require()

        row = self.branch_status()
        main = self.oid(self.cli.repo, MAIN)
        if (self.clean_head() != head or row.get("head_sha") != head
                or review.get("repo_head_sha") != head or review.get("instance_id") != row["instance_id"]
                or row.get("main_base_sha") != main):
            raise Handoff("STALE_REVIEW_RECEIPT", bbx=receipt.evidence(), branch_status=row)

        if gate_failed:
            if gate.get("ok") is not False or not commit_oid(review.get("main_base_sha")):
                raise Handoff("INVALID_GATE_RECEIPT", bbx=receipt.evidence())
            if review["main_base_sha"] != main or not self.ancestor(main, head):
                self.sync_main(head, main)
                self.last_gate_failure = None
                return Status.RETRY
            signature = gate_signature(gate)
            previous_signature, remaining_groups = self.last_gate_failure or (None, ())
            repeated = signature == previous_signature
            if self.gate_repairs >= GATE_REPAIR_LIMIT or (repeated and not remaining_groups):
                raise Handoff("REVIEW_GATE_FAILED", "Gate repair limit reached", bbx=receipt.evidence())
            groups = remaining_groups if repeated else self.gate_repair_groups(gate)
            self.gate_repairs += 1
            for index, candidates in enumerate(groups):
                repaired = False
                for candidate in candidates:
                    status = self.repair("the failed branch gate", gate, [candidate], allow_no_commits=True)
                    if status is Status.RETRY:
                        repaired = True
                if repaired:
                    # A landed repair can be partial. Keep untried scopes for the next gate result.
                    self.last_gate_failure = (signature, groups[index + 1:])
                    return Status.RETRY
            raise Handoff("REVIEW_GATE_FAILED", "No candidate slice committed a gate repair",
                          bbx=receipt.evidence())

        self.last_gate_failure = None
        verdict = review.get("verdict")
        if verdict not in ("PASS", "ISSUES_FOUND") or type(review.get("intent_aligned")) is not bool:
            raise Handoff("INVALID_REVIEW_RECEIPT", bbx=receipt.evidence())
        latest = row.get("latest_review")
        record_keys = ("round", "reviewed_sha", "main_base_sha", "contract_version", "verdict", "intent_aligned")
        if (not isinstance(latest, dict) or type(review.get("round")) is not int or review["round"] < 1
                or review.get("reviewed_sha") != head or review.get("contract_version") != row["contract_version"]
                or any(latest.get(key) != review.get(key) for key in record_keys)):
            raise Handoff("STALE_REVIEW_RECEIPT", bbx=receipt.evidence(), branch_status=row)
        if row.get("review_status") == "MAIN_DRIFTED":
            self.sync_main(head, main)
            return Status.RETRY
        if row.get("review_status") != "FRESH" or review.get("main_base_sha") != main:
            raise Handoff("STALE_REVIEW_RECEIPT", bbx=receipt.evidence(), branch_status=row)
        if verdict == "PASS":
            if review["intent_aligned"] is not True:
                raise Handoff("REVIEW_INTENT_MISMATCH", bbx=receipt.evidence())
            return Status.SUCCESS
        if self.issue_repairs >= ISSUE_REPAIR_LIMIT:
            raise Handoff("REVIEW_REPAIR_LIMIT", bbx=receipt.evidence())
        self.issue_repairs += 1
        report = self.review_report()
        rows = self.review_repair_slices(report)
        return self.repair("the archived blocking review findings",
                           report or {"out_path": review.get("out_path")}, rows)

    def review_repair_slices(self, report):
        # Avoid requiring a commit from slices unrelated to the archived findings.
        issues = report.get("issues")
        if not isinstance(issues, list) or not issues:
            return self.slices
        affected = set()
        for issue in issues:
            location = issue.get("location") if isinstance(issue, dict) else None
            path = re.sub(r":\d+(?:-\d+)?$", "", location.strip()) if nonempty(location) else ""
            if not valid_scope_path(path):
                return self.slices
            matches = {row["slice_id"] for row in self.slices
                       if self.slice_can_write(row, path)}
            if not matches:
                raise Handoff("REVIEW_REPAIR_OUT_OF_SCOPE", path, review_report=report)
            affected.update(matches)
        return [row for row in self.slices if row["slice_id"] in affected]

    def review_convergence_loop(self):
        if Retry(self.review_once, REVIEW_LIMIT) is not Status.SUCCESS:
            raise Handoff("REVIEW_CONVERGENCE_LIMIT")
        return Status.SUCCESS

    def final_precheck(self):
        row = self.branch_status()
        head = self.clean_head()
        main = self.oid(self.cli.repo, MAIN)
        if (not self.batches or not all(self.batches.values())
                or any(not self.ancestor(land["landed_oid"], head) for land in self.batches.values())):
            raise Handoff("BATCH_INCOMPLETE", self.branch)
        if (head != self.expected_head or self.review.get("repo_head_sha") != head
                or self.review.get("main_base_sha") != main or row.get("main_base_sha") != main
                or row.get("head_sha") != head or row.get("review_status") != "FRESH"
                or (row.get("latest_review") or {}).get("round") != self.review.get("round")
                or self.review.get("verdict") != "PASS" or self.review.get("intent_aligned") is not True
                or not self.ancestor(main, head) or self.oid(self.cli.repo, MAIN) != main
                or self.oid(self.child, "HEAD") != head):
            raise Handoff("STALE_FINAL_EVIDENCE", self.branch, head_sha=head)
        self.expected_head = head
        return Status.SUCCESS

    def execute(self):
        try:
            status = Sequence(
                step("EnsureBranchReady", self.ensure_branch_ready),
                step("PlanSlices", self.plan_slices),
                step("DispatchAndRecover", lambda: self.dispatch_and_recover(self.slices)),
                step("ReviewConvergenceLoop", self.review_convergence_loop),
                step("FinalPrecheck", self.final_precheck),
            )
            if status is not Status.SUCCESS:
                raise Handoff("EXPERIMENT_INCOMPLETE")
            paths = self.git_text(self.child, "diff", "--name-only", "-z",
                                  self.review["main_base_sha"], self.expected_head, "--")
        except Handoff as exc:
            head = None
            if self.initial_branch:
                try:
                    head = self.oid(self.cli.repo, self.target)
                except Handoff:
                    pass
            return {"ok": False, "branch": self.branch, "verified_sha": None,
                    "head_sha": head, "last_confirmed_head_sha": self.expected_head, "run_ids": list(self.batches),
                    "issue_repairs": self.issue_repairs, "review": self.review or None, **exc.payload}
        report = self.review_report()
        return {
            "ok": True,
            "branch": self.branch,
            "child_wt": str(self.child),
            "instance_id": self.initial_branch["instance_id"],
            "contract_version": self.initial_branch["contract_version"],
            "run_ids": list(self.batches),
            "issue_repairs": self.issue_repairs,
            "verified_sha": self.expected_head,
            "reviewed_sha": self.review["repo_head_sha"],
            "main_base_sha": self.review["main_base_sha"],
            "diff_stat": self.review.get("diff_stat"),
            "core_changes": paths.split("\0")[:-1],
            "test_evidence": {"gate": self.initial_branch["gate"], "review_out": self.review.get("out_path")},
            "review_verdict": self.review["verdict"],
            "intent_aligned": self.review["intent_aligned"],
            "problem_summary": report.get("problem_summary", self.review.get("summary")),
            "assumptions": report.get("assumptions", []),
            "open_items": report.get("open_items", []),
        }


def main(argv=None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path, help="Main repository checkout")
    parser.add_argument("--branch", required=True, help="Frozen delivery branch, for example feat/my-feature")
    parser.add_argument("--child-wt", type=Path, help="Expected registered child worktree")
    parser.add_argument("--slices", help="Inline JSON slice array or file containing one")
    parser.add_argument("--bbx-bin", default=os.environ.get("BBX_RUNTIME_BIN")
                        or "~/.gemini/config/plugins/bbx-runtime/bin/bbx")
    parser.add_argument("--timeout", type=float, default=1500, help="Per-command timeout in seconds")
    args = parser.parse_args(argv)
    if not isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be finite and positive")
    branch = args.branch.removeprefix("refs/heads/")
    if "/" not in branch:
        branch = f"feat/{branch}"
    if (not re.fullmatch(r"feat/(?:[A-Za-z0-9][A-Za-z0-9._-]{0,79}/)*[A-Za-z0-9][A-Za-z0-9._-]{0,79}", branch)
            or ".." in branch or branch.endswith(".") or any(part.endswith(".lock") for part in branch.split("/"))):
        parser.error("--branch must name a feat/* delivery branch")
    cli = BbxCliAdapter(args.bbx_bin, args.repo.expanduser().resolve(), args.timeout)
    child = args.child_wt.expanduser().resolve() if args.child_wt else None
    result = SquadExperiment(cli, branch, child, args.slices).execute()
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
