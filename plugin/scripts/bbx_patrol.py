#!/usr/bin/env python3
"""Orchestrate pinned, offline QA probes and maintain a per-repository draft basket."""

from __future__ import annotations

import ast
from collections import Counter
from contextlib import ExitStack, contextmanager
import datetime as dt
from hashlib import sha256
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
from uuid import uuid4

_PLUGIN = Path(__file__).resolve().parents[1]
for _directory in (_PLUGIN, _PLUGIN / "runtime", _PLUGIN / "scripts"):
    if str(_directory) not in sys.path:
        sys.path.insert(0, str(_directory))

import bbx_adapters
import bbx_git
import bbx_ledger
from atlas_interfaces import _python_interfaces_from_tree
from bbx_pool_home import write_private
from bbx_pool_turn import role_settings
from guards import defaults, git_fence, policy
from guards.bbx_cli_spec import BBX_SUBCOMMANDS, validate_patrol_options
import patrol_store
from patrol_store import PatrolStore, PatrolStoreError
import telemetry_store
import triage_mailer


def _object(**fields):
    return {"type": "object", "required": list(fields), "additionalProperties": False, "properties": fields}


def _array(items, maximum):
    return {"type": "array", "items": items, "maxItems": maximum}


def _enum(*values):
    return {"type": "string", "enum": list(values)}


_TOKEN = {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"}
_TEXT = {"type": "string", "minLength": 1, "maxLength": 1000}
_VALUE = {"type": "string", "maxLength": 4096}
_ASSERTION = _object(assertion_id=_TOKEN, field=_enum("exit_code", "stdout", "stderr"), expected=_VALUE)
_PROBE_LIMIT = defaults.DEFAULT_PATROL_MAX_PROBES_PER_RUN
_ISSUE_LIMIT = defaults.DEFAULT_PATROL_MAX_ISSUES_PER_RUN
PATROL_EXPLORER_SCHEMA = _object(
    probes=_array(_object(
        probe_id=_TOKEN, target=_TEXT, input_class=_TOKEN, runtime=_enum("python3", "node", "sh", "exec"),
        script={"type": "string", "maxLength": 16384},
        args=_array(_VALUE, 24), assertions=_array(_ASSERTION, 8),
    ), _PROBE_LIMIT),
    candidates=_array(_object(
        probe_id=_TOKEN, assertion_id=_TOKEN, symbol_or_route={"type": "string", "maxLength": 200},
        kind=_TOKEN, stable_rule_id=_TOKEN, title={"type": "string", "minLength": 1, "maxLength": 120},
        summary=_TEXT,
    ), _ISSUE_LIMIT),
)
PATROL_SKEPTIC_SCHEMA = _object(
    verdicts=_array(_object(
        fingerprint={"type": "string", "pattern": "^[0-9a-f]{64}$"},
        verdict=_enum("confirmed", "rejected", "insufficient"), evidence=_TEXT,
    ), _ISSUE_LIMIT),
)

_NODE_LEADING_FLAGS = frozenset({
    "--no-warnings", "--experimental-strip-types", "--experimental-transform-types",
    "--input-type=module", "--input-type=commonjs",
})

# The outer driver exits zero so the foundation reads the receipt even when the target exits nonzero.
_PROBE_DRIVER = r"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

argv = json.loads(sys.argv[1])
destination = Path(os.environ["PATROL_RESULT_PATH"])
env = {key: value for key, value in os.environ.items() if not key.startswith("PATROL_")}
receipt = {"binding": sys.argv[2], "target_invoked": False, "phase": "launch"}
with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
    try:
        target = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr)
    except FileNotFoundError:
        receipt["status"] = "MISSING_DEPENDENCY"
    except OSError:
        receipt["status"] = "SCRIPT_LAUNCH_ERROR"
    else:
        receipt.update(target_invoked=True, phase="target", exit_code=target.returncode)
        if max(stdout.tell(), stderr.tell()) > 4096:
            receipt["status"] = "OUTPUT_LIMIT"
        else:
            stdout.seek(0)
            stderr.seek(0)
            output, errors = (stream.read(4097).decode("utf-8", errors="replace") for stream in (stdout, stderr))
            if target.returncode and re.search(
                r"(?m)^(?:SyntaxError:|.*: (?:syntax error|Syntax error))", errors
            ):
                receipt["status"] = "SCRIPT_SYNTAX_ERROR"
            elif target.returncode and re.search(
                r"(?m)(?:sandbox_apply:\s*Operation not permitted|\bsandbox-exec:|ERR_UNKNOWN_FILE_EXTENSION)",
                errors,
            ):
                receipt["status"] = "SCRIPT_LAUNCH_ERROR"
            elif target.returncode and re.search(
                r"(?m)^(?:ModuleNotFoundError:|ImportError:|.*Cannot find (?:module|package)"
                r"|.*ERR_MODULE_NOT_FOUND|.*command not found|.*: not found$|dyld.*Library not loaded:)",
                errors,
            ):
                receipt["status"] = "MISSING_DEPENDENCY"
            elif target.returncode < 0:
                receipt["status"] = "TARGET_ABNORMAL_EXIT"
            else:
                receipt.update(status="OBSERVED", stdout=output, stderr=errors)
fd, temporary = tempfile.mkstemp(dir=destination.parent)
with os.fdopen(fd, "w", encoding="utf-8") as stream:
    json.dump(receipt, stream)
os.replace(temporary, destination)
"""

_SCRIPT_ERRORS = {"SCRIPT_SYNTAX_ERROR", "SCRIPT_LAUNCH_ERROR"}
_OBSERVATIONS = _SCRIPT_ERRORS | {"OBSERVED", "MISSING_DEPENDENCY", "TARGET_ABNORMAL_EXIT", "OUTPUT_LIMIT"}
_OK_PROBES = {"PASS", "ASSERTION_FAILED", "TARGET_ABNORMAL_EXIT"}
_INFRASTRUCTURE_ERRORS = {"SEATBELT_UNAVAILABLE", "PROBE_SETUP_FAILED", "PROCESS_CLEANUP_FAILED"}
_CALENDAR_RANGES = {"Minute": (0, 59), "Hour": (0, 23), "Day": (1, 31), "Weekday": (0, 7), "Month": (1, 12)}


def _json(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value):
    return sha256(_json(value).encode()).hexdigest()


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return result


def _invalid_constant(value):
    raise ValueError(f"Invalid JSON constant {value}")


def _load_json(raw):
    return json.loads(raw, object_pairs_hook=_unique_fields, parse_constant=_invalid_constant)


def _validate_schema(value, schema):
    """Validate the subset used by the two structured model response schemas."""
    kind = schema["type"]
    if kind == "object":
        if type(value) is not dict or value.keys() != schema["properties"].keys():
            raise ValueError("Unexpected structured output fields")
        for key, field in schema["properties"].items():
            _validate_schema(value[key], field)
    elif kind == "array":
        if type(value) is not list or len(value) > schema["maxItems"]:
            raise ValueError("Invalid structured output array")
        for item in value:
            _validate_schema(item, schema["items"])
    elif (type(value) is not str or not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", 4096)
          or re.search(r"[\x00\ud800-\udfff]", value) or (schema.get("enum") and value not in schema["enum"])
          or (schema.get("pattern") and not re.fullmatch(schema["pattern"], value))):
        raise ValueError("Invalid structured output string")


def _review_output(turn, schema):
    if not turn.ok:
        raise PatrolStoreError(turn.reason or "Model turn failed")
    try:
        payload = _load_json(turn.raw_text)
        _validate_schema(payload, schema)
    except (ValueError, TypeError, RecursionError) as exc:
        raise PatrolStoreError(f"Invalid structured patrol output: {exc}") from exc
    return payload


def _git(repo, *args):
    return bbx_git._git(repo, *args, env=bbx_git._local_git_environment(), timeout=15, capture_output=True)


def _repo_root(repo):
    return Path(os.fsdecode(_git(repo, "rev-parse", "--show-toplevel").stdout).removesuffix("\n")).resolve()


def _pin_head(repo):
    try:
        return _git(repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}").stdout.decode().strip()
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1:
            return None
        raise


@contextmanager
def _journal_dir(store, *children):
    """Read complete records without creating directories or lock files."""
    with ExitStack() as stack:
        open_dir = telemetry_store._open_directory
        try:
            fd = stack.enter_context(open_dir(store.root.parent.parent))
            for part in ("patrol", store.root.name, *children):
                fd = stack.enter_context(open_dir(part, dir_fd=fd))
        except FileNotFoundError:
            yield None
        else:
            yield fd


def _issues(store):
    with _journal_dir(store, "basket") as fd:
        return list(patrol_store._issues(fd).values()) if fd is not None else []


def _run_history(store):
    with _journal_dir(store) as fd:
        return patrol_store._runs(fd).values() if fd is not None else ()


def _tracked_entries(repo, oid):
    entries = {}
    for record in _git(repo, "ls-tree", "-r", "-z", oid).stdout.split(b"\0"):
        if record:
            fields, path = record.split(b"\t", 1)
            mode, kind, blob = fields.decode().split()
            if kind == "blob" and mode in ("100644", "100755"):
                try:
                    entries[path.decode("utf-8")] = (mode, blob)
                except UnicodeDecodeError:
                    continue
    return entries


def _open_assumptions(repo):
    assumptions = []
    for run_id in reversed(bbx_ledger.list_run_ids(repo)[-12:]):
        try:
            run = bbx_ledger.load_run_state(repo, run_id, readonly=True)
        except bbx_ledger.LedgerError:
            continue
        if run["landed"] or run["abandoned"]:
            continue
        for name, state in run["slices"].items():
            if state["rounds"]:
                items = state["rounds"][-1].get("assumptions") or ()
                assumptions.extend({"slice": name, "text": item[:400]} for item in items if isinstance(item, str))
    return assumptions[:12]


def _test_scope(repo, oid, entries, store):
    recent = Counter()
    commits = _git(repo, "rev-list", "--first-parent", "--max-count=5", oid).stdout.decode().split()
    for age, commit in enumerate(commits):
        changed = _git(repo, "diff-tree", "--root", "--first-parent", "-m", "--no-commit-id", "--name-only",
                       "--no-renames", "-r", "-z", commit).stdout.split(b"\0")
        for name in filter(None, changed):
            recent[os.fsdecode(name)] += len(commits) - age
    with _journal_dir(store) as fd:
        frontier = patrol_store._coverage(fd).values() if fd is not None else ()
    covered = {item["target"] for item in frontier if item.get("result") in _OK_PROBES}
    ranked = []
    for path, (mode, blob) in entries.items():
        file = Path(path)
        public = mode == "100755" or file.stem in {"__main__", "cli", "main", "index"} or "bin" in file.parts
        if not public and path not in recent:
            continue
        if not public and file.suffix not in {".py", ".js", ".mjs", ".ts", ".sh", ".go", ".rs", ".rb", ".java"}:
            continue
        risk = 3 * recent[path] + 4 * public + 2 * (path not in covered)
        ranked.append((risk, path, blob))
    targets = []
    for risk, path, blob in sorted(ranked, key=lambda item: (-item[0], item[1]))[:16]:
        symbols = []
        if path.endswith(".py") and int(_git(repo, "cat-file", "-s", blob).stdout) <= 128 * 1024:
            try:
                tree = ast.parse(_git(repo, "cat-file", "blob", blob).stdout)
                symbols = [name for name, *_ in _python_interfaces_from_tree(tree)][:10]
            except (SyntaxError, ValueError, RecursionError):
                pass
        targets.append({"target": path, "symbols": symbols, "risk": risk, "previously_covered": path in covered})
    return {"targets": targets, "assumptions": _open_assumptions(repo), "probe_budget": _PROBE_LIMIT}


def _probe_key(probe):
    assertions = sorted({(item["field"], item["expected"]) for item in probe["assertions"]})
    return (probe["target"], probe["runtime"], probe.get("script", ""), tuple(probe["args"]), tuple(assertions))


def _valid_probes(payload, entries):
    ids = Counter(probe["probe_id"] for probe in payload["probes"])
    for probe in payload["probes"]:
        path, runtime = probe["target"], probe["runtime"]
        has_script = bool(probe.get("script", "").strip())
        if ids[probe["probe_id"]] != 1 or path not in entries:
            continue
        try:
            normalized = git_fence.normalize_rel_repo_path(path)
        except git_fence.SchemaError:
            continue
        if normalized != path:
            continue
        if has_script and runtime == "exec":
            continue
        if not has_script and runtime == "exec" and entries[path][0] != "100755":
            continue
        if len({item["assertion_id"] for item in probe["assertions"]}) != len(probe["assertions"]):
            continue
        yield probe


def _probe_argv(probe):
    runner = {
        "python3": [sys.executable, "-B"], "node": ["node"], "sh": ["/bin/sh"], "exec": [],
    }[probe["runtime"]]
    script = probe.get("script", "")
    if not script.strip():
        return [*runner, "./" + probe["target"], *probe["args"]]
    args = list(probe["args"])
    if probe["runtime"] == "python3":
        return [sys.executable, "-B", "-c", script, *args]
    if probe["runtime"] == "sh":
        return ["/bin/sh", "-c", script, "--", *args]
    leading = []
    while args and args[0] in _NODE_LEADING_FLAGS:
        leading.append(args.pop(0))
    if "--no-warnings" not in leading:
        leading.insert(0, "--no-warnings")
    if not any(flag.startswith("--input-type=") for flag in leading):
        uses_esm = bool(re.search(r"(?m)^\s*(?:import|export)\b|\bimport\.meta\b|\bawait\s+", script))
        uses_cjs = bool(re.search(r"\brequire\s*\(", script))
        if uses_esm and not uses_cjs:
            leading.append("--input-type=module")
    return ["node", *leading, "-e", script, *(["--", *args] if args else [])]


def _run_probe(repo, oid, probe):
    binding = uuid4().hex
    argv = _json(_probe_argv(probe))
    driver = shlex.quote(sys.executable)
    arguments = shlex.join([argv, binding])
    cmd = driver + ' -B "$PATROL_REPRO_SCRIPT" ' + arguments
    host = bbx_git.run_patrol_probe_cmd(repo, pinned_oid=oid, probe_cmd=cmd, probe_script=_PROBE_DRIVER)
    result = _classify_probe(host, probe["assertions"], binding)
    if result["status"] in _INFRASTRUCTURE_ERRORS:
        raise PatrolStoreError(result["status"])
    return {**result, "host_receipt_digest": _digest({"oid": oid, "probe": probe, "receipt": host})}


def _classify_probe(host, assertions, binding):
    if host.get("timed_out"):
        return {"status": "PROBE_TIMEOUT"}
    if not host.get("ok") or host.get("exit_code") != 0:
        return {"status": {
            "PATROL_RESULT_INVALID": "INVALID_RECEIPT", "SEATBELT_UNAVAILABLE": "SEATBELT_UNAVAILABLE",
            "PATROL_PROBE_SETUP_FAILED": "PROBE_SETUP_FAILED",
            "PATROL_PROCESS_GROUP_CLEANUP_FAILED": "PROCESS_CLEANUP_FAILED",
        }.get(host.get("reason"), "SCRIPT_LAUNCH_ERROR")}
    receipt = host.get("result")
    if not isinstance(receipt, dict) or receipt.get("binding") != binding:
        return {"status": "MISSING_RECEIPT"}
    status = receipt.get("status")
    if not isinstance(status, str) or status not in _OBSERVATIONS:
        return {"status": "INVALID_RECEIPT"}
    invoked, phase, code = (receipt.get(key) for key in ("target_invoked", "phase", "exit_code"))
    if invoked is False and phase == "launch" and code is None and status in {"MISSING_DEPENDENCY", "SCRIPT_LAUNCH_ERROR"}:
        return {"status": status}
    if invoked is not True or phase != "target" or type(code) is not int:
        return {"status": "INVALID_RECEIPT"}
    if status not in {"OBSERVED", "TARGET_ABNORMAL_EXIT"}:
        return {"status": status}
    if (code < 0) != (status == "TARGET_ABNORMAL_EXIT"):
        return {"status": "INVALID_RECEIPT"}
    if not assertions:
        return {"status": "ZERO_ASSERTIONS"}
    result = {"target_invoked": True, "phase": phase, "exit_code": code}
    if status == "TARGET_ABNORMAL_EXIT":
        return {**result, "status": status}
    if not all(isinstance(receipt.get(field), str) for field in ("stdout", "stderr")):
        return {"status": "INVALID_RECEIPT"}
    if code != 0 and receipt["stdout"] == "" and receipt["stderr"].strip() and all(
        item["field"] == "stdout" for item in assertions
    ):
        return {**result, "status": "SCRIPT_LAUNCH_ERROR", "stderr_excerpt": receipt["stderr"][:400]}
    values = {"exit_code": str(code), "stdout": receipt["stdout"], "stderr": receipt["stderr"]}
    diffs = {}
    for assertion in assertions:
        expected, observed = assertion["expected"], values[assertion["field"]]
        if expected != observed:
            diffs[assertion["assertion_id"]] = {"field": assertion["field"], "expected": expected, "observed": observed}
    return {**result, "status": "ASSERTION_FAILED" if diffs else "PASS", "differences": diffs}


def _failure_signal(result, assertion_id):
    if result.get("target_invoked") is not True:
        return None
    if result["status"] == "TARGET_ABNORMAL_EXIT":
        return {"phase": result["phase"], "exit_code": result["exit_code"]}
    if difference := result.get("differences", {}).get(assertion_id):
        return {"assertion_id": assertion_id, **difference}
    return None


def _coverage_pass(repo, oid, store, payload, entries, remaining):
    checked, results, diagnostics, seen = {}, {}, {}, set()
    for probe in _valid_probes(payload, entries):
        key = _probe_key(probe)
        if key in seen:
            checked[probe["probe_id"]] = probe
            continue
        if len(seen) >= remaining:
            continue
        seen.add(key)
        result = _run_probe(repo, oid, probe)
        store.record_coverage({
            "oid": oid, "target": probe["target"], "input_class": probe["input_class"],
            "result": result["status"], "host_receipt_digest": result["host_receipt_digest"],
        })
        checked[probe["probe_id"]] = probe
        results[probe["probe_id"]] = result["status"]
        if excerpt := result.get("stderr_excerpt"):
            diagnostics[probe["probe_id"]] = re.sub(r"/(?:private/)?(?:var/folders|Users|home)/[^\s:'\"]+", "<path>", excerpt)
    return checked, results, diagnostics


def _explore(args, repo, oid, store, entries, scope):
    review = dict(backend=bbx_adapters.DEFAULT_BACKEND, repo_dir=str(repo), role="patrol", checkout_oid=oid,
                  output_schema=PATROL_EXPLORER_SCHEMA, effort=args.effort, model=args.model)
    prompt = (
        "Audit ordinary functional behavior with synthetic offline fixtures. Work from this risk-ranked scope. "
        "For each probe, set target to the actual committed source file under test (never a generic wrapper script). "
        "For directly executable CLI entry points, leave script empty (\"\") and pass literal argv in args; "
        "for library modules (.ts, .js, .py) or multi-step repros, put a self-contained offline test in script "
        "using runtime python3, node, or sh (never invoke sandbox-exec or repo shell wrappers inside a probe). "
        "The host executes probes in a read-only checkout with writable TMPDIR and no network: always put temporary "
        "files under TMPDIR (never dir='.' or /tmp), and avoid shell here-documents. "
        "Assertions compare exit_code (decimal string), stdout or stderr exactly. Give each test an "
        "input_class. Link each finding to one probe_id and the relevant assertion_id. Use a stable behavior rule "
        "identifier. Use empty arrays for no findings or probes.\n"
        + _json({"focus": args.focus, "scope": scope})
    )
    turn = bbx_adapters.run_review(prompt_text=prompt, **review)
    payload = _review_output(turn, PATROL_EXPLORER_SCHEMA)
    checked, results, diagnostics = _coverage_pass(repo, oid, store, payload, entries, _PROBE_LIMIT)
    counts = Counter(results.values())
    remaining = _PROBE_LIMIT - len(results)
    retry = bool(turn.session_id and remaining and counts.keys() <= _SCRIPT_ERRORS | {"ZERO_ASSERTIONS"})
    if retry:
        prompt = ("Return corrected probes and candidate links for the same pinned commit. "
                  "The host found no effective test or all selected tests failed to launch. Diagnostics: "
                  + _json({"probe_results": results, "stderr_excerpts": diagnostics, "remaining_budget": remaining}))
        turn = bbx_adapters.run_review(prompt_text=prompt, session_id=turn.session_id, **review)
        payload = _review_output(turn, PATROL_EXPLORER_SCHEMA)
        checked, results, _ = _coverage_pass(repo, oid, store, payload, entries, remaining)
        counts.update(results.values())
    return payload["candidates"], checked, dict(counts), retry


def _reproduced(repo, oid, store, entries, candidates, checked):
    accepted = {}
    repeats = {}
    active = {issue["fingerprint"] for issue in _issues(store) if issue["status"] != patrol_store.CLOSED}
    for candidate in candidates:
        probe = checked.get(candidate["probe_id"])
        if not probe:
            continue
        assertion_id = candidate["assertion_id"]
        if assertion_id not in {item["assertion_id"] for item in probe["assertions"]}:
            continue
        path = probe["target"]
        finding = {key: value for key, value in candidate.items() if key not in {"probe_id", "assertion_id"}}
        finding.update(norm_rel_path=path, target_content_hash=entries[path][1])
        try:
            fingerprint = patrol_store.stable_fingerprint(
                path, finding["symbol_or_route"], finding["kind"], finding["stable_rule_id"],
            )
            suppressed = store.is_suppressed(
                stable_rule_id=finding["stable_rule_id"], norm_rel_path=path,
                target_content_hash=finding["target_content_hash"],
            )
        except PatrolStoreError:
            continue
        if fingerprint in accepted or fingerprint in active or suppressed:
            continue
        if probe["probe_id"] not in repeats:
            repeats[probe["probe_id"]] = [_run_probe(repo, oid, probe) for _ in range(2)]
        first, second = repeats[probe["probe_id"]]
        signal = _failure_signal(first, assertion_id)
        if signal is not None and signal == _failure_signal(second, assertion_id):
            accepted[fingerprint] = {
                "finding": finding, "evidence": signal,
                "host_receipts": [first["host_receipt_digest"], second["host_receipt_digest"]],
                "input_class": probe["input_class"],
                "probe": {key: probe[key] for key in ("target", "runtime", "script", "args", "assertions")},
            }
    return accepted


def _skeptic(args, repo, oid, store, run_id, candidates):
    if not candidates:
        return []
    instructions = (_PLUGIN / "runtime" / "prompts" / "PATROL_SKEPTIC_PROMPT.md").read_text(encoding="utf-8")
    prompt = instructions + "\nReturn one verdict per supplied fingerprint. Host evidence follows.\n" + _json(candidates)
    turn = bbx_adapters.run_review(
        backend=bbx_adapters.DEFAULT_BACKEND, repo_dir=str(repo), prompt_text=prompt, role="reviewer",
        readonly=True, checkout_oid=oid, output_schema=PATROL_SKEPTIC_SCHEMA, effort=args.effort, model=args.model,
    )
    verdicts = _review_output(turn, PATROL_SKEPTIC_SCHEMA)["verdicts"]
    ids = [item["fingerprint"] for item in verdicts]
    if len(ids) != len(set(ids)) or set(ids) != candidates.keys() or any(not item["evidence"].strip() for item in verdicts):
        raise PatrolStoreError("Skeptic must return one evidenced verdict for each candidate")
    return [store.add_draft(run_id, candidates[item["fingerprint"]]["finding"])
            for item in verdicts if item["verdict"] == "confirmed"]


def _skip_reason(store, oid, scheduled):
    if scheduled and policy.is_workspace_paused_fast(str(store.repo)):
        return "SKIPPED_PAUSED"
    history = list(_run_history(store))
    if any(run.get("pinned_oid") == oid for run in history):
        return "SKIPPED_OID_BUDGET"
    if scheduled:
        used = [dt.datetime.fromisoformat(run["started_at"]) for run in history if "started_at" in run]
        now = dt.datetime.now(dt.timezone.utc)
        if used and (now - max(used)).total_seconds() < defaults.DEFAULT_PATROL_COOLDOWN_SEC:
            return "SKIPPED_COOLDOWN"
        if sum(issue["status"] == patrol_store.VERIFIED_DRAFT for issue in _issues(store)) >= store.max_open_drafts:
            return "SKIPPED_DRAFT_LIMIT"
    return None


def _runtime_dependencies():
    if sys.platform != "darwin" or not os.access("/usr/bin/sandbox-exec", os.X_OK):
        raise PatrolStoreError("Patrol requires macOS Seatbelt (sandbox-exec)")
    if not sys.executable or not os.access(sys.executable, os.X_OK):
        raise PatrolStoreError("Patrol requires the host Python executable")
    if not bbx_adapters._find_codex():
        raise PatrolStoreError("Codex CLI is unavailable")


def _run_pinned(args, repo, oid, store):
    if reason := _skip_reason(store, oid, args.scheduled):
        return {"status": reason, "pinned_oid": oid}
    entries = _tracked_entries(repo, oid)
    scope = _test_scope(repo, oid, entries, store)
    run_id = f"patrol_{uuid4().hex}"
    run = {"run_id": run_id, "pinned_oid": oid, "started_at": dt.datetime.now(dt.timezone.utc).isoformat(),
           "scheduled": args.scheduled, "status": "STARTED", "scope": scope}
    # Claim the OID before the first model turn, even if the process is interrupted.
    store.record_run(run_id, run)
    try:
        candidates, checked, counts, retried = _explore(args, repo, oid, store, entries, scope)
        run.update(probe_results=counts, explorer_retried=retried)
        reproduced = _reproduced(repo, oid, store, entries, candidates, checked)
        run["reproduced"] = reproduced
        if reproduced:
            store.record_run(run_id, run)
        drafts = _skeptic(args, repo, oid, store, run_id, reproduced)
        run.update(status="COMPLETED", issue_ids=[item["issue"]["issue_id"] for item in drafts if "issue" in item])
    except (PatrolStoreError, OSError, subprocess.SubprocessError) as exc:
        run.update(ok=False, status="FAILED", detail=str(exc))
    return store.record_run(run_id, run)


def _run(args, repo, store):
    oid = _pin_head(repo)
    if not oid:
        return {"status": "SKIPPED_NO_COMMIT"}
    if reason := _skip_reason(store, oid, args.scheduled):
        return {"status": reason, "pinned_oid": oid}
    if args.scheduled and not bbx_adapters.check_proxy_health_silent()["ok"]:
        return {"status": "SKIPPED_OFFLINE", "pinned_oid": oid}
    role_settings("patrol", args.effort, args.model)
    _runtime_dependencies()
    with store._locked():
        pass
    with ExitStack() as stack:
        try:
            stack.enter_context(bbx_ledger._file_lock(store.root / ".run.lock", blocking=False))
        except BlockingIOError:
            return {"status": "SKIPPED_BUSY", "pinned_oid": oid}
        return _run_pinned(args, repo, oid, store)


def _calendar(raw):
    try:
        value = _load_json(raw)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError("--calendar expects a launchd calendar JSON object or array") from exc
    entries = value if isinstance(value, list) else [value]
    if not entries or any(
        not isinstance(entry, dict) or not entry or any(
            key not in _CALENDAR_RANGES or type(number) is not int
            or not _CALENDAR_RANGES[key][0] <= number <= _CALENDAR_RANGES[key][1]
            for key, number in entry.items()
        )
        for entry in entries
    ):
        raise ValueError("Invalid launchd StartCalendarInterval")
    return value


def _read_plist(path, label):
    try:
        with telemetry_store.open_regular(path) as fd, os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read()
    except FileNotFoundError:
        return None, None
    plist = plistlib.loads(raw)
    if not isinstance(plist, dict) or plist.get("Label") != label:
        raise ValueError("Timer plist label must match the selected launchd service")
    return raw, plist


def _bootstrap(domain, path):
    subprocess.run(["/bin/launchctl", "bootstrap", domain, str(path)], check=True, capture_output=True, timeout=15)


def manage_schedule(repo, action, *, calendar=None, plist_dir=None):
    label = f"{defaults.PATROL_TIMER_LAUNCHD_PREFIX}.{telemetry_store.hash_repo(str(repo))}"
    directory = Path.home() / "Library" / "LaunchAgents" if plist_dir is None else Path(plist_dir)
    interval = _calendar(calendar) if action == "enable" else None
    path = triage_mailer.launchd_plist_path(label, directory, create_dir=action == "enable")
    result = {"label": label, "plist": str(path)}
    if action == "status":
        _, current = _read_plist(path, label)
        return {**result, "installed": current is not None, "calendar": (current or {}).get("StartCalendarInterval")}
    domain = f"gui/{os.getuid()}"
    service = f"{domain}/{label}"
    if action == "disable" and not path.parent.exists():
        triage_mailer.bootout_launchd_service(service)
        return {**result, "installed": False}
    with bbx_ledger._file_lock(path.with_name(f".{label}.lock")):
        path = triage_mailer.launchd_plist_path(label, directory)
        previous, _ = _read_plist(path, label)
        triage_mailer.bootout_launchd_service(service)
        if action == "disable":
            path.unlink(missing_ok=True)
            return {**result, "installed": False}
        script = Path.home() / policy.BBX_INSTALLED_PLUGIN.removeprefix("~/") / "runtime" / "bbx.py"
        config = {
            "Label": label,
            "ProgramArguments": [sys.executable or "/usr/bin/python3", "-B", str(script),
                                 "patrol", str(repo), "run", "--scheduled"],
            "StartCalendarInterval": interval,
            "RunAtLoad": False,
            "EnvironmentVariables": {"PATH": os.pathsep.join(dict.fromkeys((
                "/opt/homebrew/bin", "/usr/local/bin", *os.defpath.split(os.pathsep),
            )))},
        }
        try:
            write_private(path, plistlib.dumps(config))
            _bootstrap(domain, path)
        except (OSError, subprocess.SubprocessError):
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                write_private(path, previous)
                _bootstrap(domain, path)
            raise
    return {**result, "installed": True, "calendar": interval}


def _dismiss(store, issue_id, reason, note, ttl_days):
    ttl = 30 if ttl_days is None else int(ttl_days)
    if ttl <= 0:
        raise ValueError("--ttl-days must be positive")
    with store._locked() as dirs:
        issues = patrol_store._issues(dirs["basket"])
        issue = patrol_store._find_issue(issues, issue_id)
        if issue["status"] != patrol_store.CLOSED:
            if "github_pending_repo" in issue:
                raise PatrolStoreError("Resolve the pending GitHub publication before closing")
            suppression = {
                key: issue[key] for key in ("stable_rule_id", "norm_rel_path", "target_content_hash")
            }
            suppression.update(ttl_days=ttl, created_at=store._clock().isoformat())
            patrol_store._append(dirs["root"], patrol_store._SUPPRESSIONS, suppression)
            issue = patrol_store._record_issue(
                dirs, issues, issue_id, "status_changed", status=patrol_store.CLOSED, reason=reason, note=note,
            )
            patrol_store._write_state(dirs, issues=issues)
    return {"issue": issue}


def _find_issue(store, issue_id):
    for issue in _issues(store):
        if issue["issue_id"] == issue_id:
            return issue
    raise PatrolStoreError("Unknown patrol issue")


def _handoff(store, issue_id, note):
    issue = _find_issue(store, issue_id)
    if issue["status"] == patrol_store.CLOSED:
        raise PatrolStoreError("Closed issues cannot be handed off")
    path = issue["norm_rel_path"]
    regression = f"tests/test_patrol_{issue['fingerprint'][:12]}.py"
    run = store.read_run(issue["run_id"]) or {}
    datum = run.get("reproduced", {}).get(issue["fingerprint"], {})
    context = {key: datum[key] for key in ("evidence", "input_class", "probe") if key in datum}
    slices = [{
        "slice_id": f"patrol-{issue['fingerprint'][:12]}",
        "intent": issue["summary"],
        "objective": note or issue["title"],
        "context_refs": [path],
        "disambiguation": _json({"pinned_oid": run.get("pinned_oid"), **context}),
        "acceptance": ["Add a deterministic regression that fails before the fix and passes afterward."],
        "scope": {"allowed": [path, regression], "protected": []},
        "verify_cmd": f"python3 -B -m unittest {regression}",
    }]
    return {"issue_id": issue_id, "manifest": str(store.export_handoff_slices(issue_id, slices))}


def handle_cli(args):
    """Dispatch the patrol subcommand through the unified BBX CLI."""
    flags = {}
    for option in BBX_SUBCOMMANDS["patrol"].options:
        value = getattr(args, option.dest or option.flag[2:].replace("-", "_"))
        if value is not None and value is not False:
            flags[option.flag] = value if isinstance(value, str) else ""
    validate_patrol_options(args.action, flags)
    repo = _repo_root(args.repo)
    primary = Path(policy.workspace_root(str(repo)))
    action = args.action
    if action == "schedule":
        operation = "enable" if args.enable else "disable" if args.disable else "status"
        try:
            return manage_schedule(primary, operation, calendar=args.calendar)
        except (triage_mailer.LaunchdError, plistlib.InvalidFileException) as exc:
            raise PatrolStoreError(str(exc)) from exc
    store = PatrolStore(primary, max_open_drafts=defaults.DEFAULT_PATROL_MAX_OPEN_DRAFTS, max_issues_per_run=_ISSUE_LIMIT)
    if action == "run":
        return _run(args, repo, store)
    if action == "list":
        return {"issues": [row for row in _issues(store) if not args.status or row["status"] == args.status]}
    if action == "show":
        return {"issue": _find_issue(store, args.issue)}
    if action == "dismiss":
        return _dismiss(store, args.issue, args.reason, args.note, args.ttl_days)
    if action == "publish":
        number = store.publish_issue_to_github(args.issue, args.github_repo)
        return {"issue_id": args.issue, "github_issue_number": number}
    return _handoff(store, args.issue, args.note)
