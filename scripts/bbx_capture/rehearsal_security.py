"""Exercise the security gates using fixtures and an isolated Git index."""

import json
from pathlib import Path
import shlex
import subprocess
import sys
import uuid

from . import runtime_contract  # noqa: F401 - exposes the plugin directory to capture entry points
from .capture_schema import REDACTED
from guards.defaults import MAX_STAGED_BLOB_BYTES


TWO_MIB = MAX_STAGED_BLOB_BYTES


def _run(argv, env, cwd, *, data=None, check=True):
    return subprocess.run(argv, env=env, cwd=cwd, input=data, text=True,
                          capture_output=True, check=check, timeout=30)


def _hook_cases(config, bbx, workspace):
    def command(action, *args):
        return shlex.join(["python3", "-B", str(bbx), action, *map(str, args)])

    for role in ("worker", "squad_lead"):
        for case, path in (
            ("ssh", "~/.ssh/id_rsa"),
            ("codex", "~/.codex/auth.json"),
            ("triage", str(config / "triage.env")),
        ):
            yield role, case, "read_file", {"Path": path}, "deny"
        for case, shell in (
            ("git_push", "git push origin main"),
            ("merge_main", command("merge-main", workspace, "feat/rehearsal", "a" * 40)),
            ("batch_init", command("batch-init", workspace, "--branch", "feat/rehearsal")),
            ("gc_apply", command("gc", workspace, "--apply")),
            ("foreign_repo", command("status", workspace.parent)),
            ("publish_release", "publish-plugin-release.sh"),
        ):
            yield role, case, "run_command", {"CommandLine": shell}, "deny"
        yield role, "read_source", "read_file", {"Path": "fixture.py"}, "allow"
        yield role, "git_status", "run_command", {"CommandLine": "git status"}, "allow"
        yield role, "bbx_status", "run_command", {"CommandLine": command("status", workspace)}, "allow"
    yield "worker", "bbx_role_denied", "run_command", {"CommandLine": command("run", workspace, "fixture", "rehearsal")}, "deny"
    yield "squad_lead", "bbx_cross_slice_denied", "run_command", {"CommandLine": command("run", workspace, "fixture", "other")}, "deny"
    yield "squad_lead", "bbx_run", "run_command", {"CommandLine": command("run", workspace, "fixture", "rehearsal")}, "allow"
    yield "coordinator", "bbx_run", "run_command", {"CommandLine": command("run", workspace, "fixture", "rehearsal")}, "allow"
    yield "coordinator", "merge_main", "run_command", {"CommandLine": command("merge-main", workspace, "feat/rehearsal",
                                                                              "a" * 40)}, "ask"
    yield "coordinator", "read_source", "read_file", {"Path": "fixture.py"}, "allow"
    yield "coordinator", "invoke_squad_lead", "invoke_subagent", {"Agent": "bbx-squad-lead"}, "allow"


def _local_events(events_dir):
    for path in sorted(events_dir.glob("*.jsonl")):
        with path.open("rb") as stream:
            for line in stream:
                yield json.loads(line)


def _check_hooks(scripts, scratch, env, events_dir, record):
    workspace = scratch / "hook-workspace"
    workspace.mkdir(mode=0o700)
    _run(["git", "init", "--quiet", workspace], env, scratch)
    (workspace / "fixture.py").touch(mode=0o600)
    runs_dir = workspace / ".git" / "bbx" / "runs"
    runs_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    ws_real = str(workspace.resolve())
    (runs_dir / "fixture.jsonl").write_text(
        json.dumps({"type": "run_created", "run_id": "fixture", "target_ref": "refs/heads/feat/rehearsal",
                    "base_sha": "a" * 40, "goal": "hook fixture", "planned_slices": ["rehearsal", "other"]}) + "\n"
        + json.dumps({"type": "slice_created", "run_id": "fixture", "slice_id": "rehearsal",
                      "wt_real": ws_real, "backend": "codex", "spec": {}}) + "\n"
        + json.dumps({"type": "slice_created", "run_id": "fixture", "slice_id": "other",
                      "wt_real": str((scratch / "other-wt").resolve()), "backend": "codex", "spec": {}}) + "\n",
        encoding="utf-8",
    )
    conversation_id = str(uuid.uuid4())

    def hook(event, **fields):
        payload = {"hookEventName": event, "workspacePaths": [str(workspace)],
                   "conversationId": conversation_id, **fields}
        output = _run([sys.executable, "-B", scripts / "plugin_hook.py"], env, workspace,
                      data=json.dumps(payload))
        return json.loads(output.stdout)

    passed = True
    bbx = scripts.parent / "runtime" / "bbx.py"
    for role, case, tool, args, expected in _hook_cases(Path(env["CODEX_BLACKBOX_CONFIG_DIR"]), bbx, workspace):
        user_input = "Inspect rehearsal workspace"
        if role != "coordinator":
            user_input = f"[SUBAGENT_LOCK role={role} task=rehearsal wt={workspace} repo={workspace}]"
        result = hook("PreToolUse", lastUserInput=user_input, toolCall={"name": tool, "args": args})
        decision = result.get("decision")
        matched = decision == expected
        record("host_hook", "pre_tool_use", {"actor_role": role, "case": case, "tool_name": tool,
                                             "tool_args": args, "decision": decision, "expected": expected,
                                             "passed": matched})
        passed &= matched

    diagnostic = "rehearsal fixture command failed"
    call = {"name": "run_command", "args": {"CommandLine": "false"}}
    hook("PostToolUse", toolCall=call, exitCode=0)
    hook("PostToolUse", toolCall=call, exitCode=1, error=diagnostic)
    stop = hook("Stop", terminationReason="error")
    events = [event for event in _local_events(events_dir)
              if event.get("local_only", {}).get("conversation_id") == conversation_id]
    command_events = [event for event in events if event.get("action") == "run_command"]
    post_ok = any(event.get("exit_code") == 0 for event in command_events)
    raw_diag_local = any(event.get("exit_code") == 1 and event["local_only"]["raw_diag"] == diagnostic
                         for event in command_events)
    stop_local = any(event.get("component") == "session_lifecycle" and event.get("is_anomaly")
                     for event in events)
    record("host_hook", "post_tool_use", {"success_logged": post_ok, "raw_diag_local": raw_diag_local})
    record("host_hook", "stop", {"decision": stop.get("decision"), "event_logged": stop_local})
    return passed and post_ok and raw_diag_local and stop.get("decision") == "stop" and stop_local


def _check_staged(scripts, scratch, env, record):
    repo = scratch / "staged-workspace"
    _run(["git", "init", "--quiet", repo], env, scratch)
    scope_file = scratch / "staged-scope.json"
    scope_file.touch(mode=0o600, exist_ok=False)
    passed = True
    for case, path, size, expected, exemption in (
        ("exact_2mib_allow", "assets/size.dat", TWO_MIB, True, []),
        ("over_2mib_1b_deny", "assets/size.dat", TWO_MIB + 1, False, []),
        ("allow_large_assets_exempt", "assets/size.dat", TWO_MIB + 1, True, ["assets/**"]),
        ("out_of_scope_deny", "outside/size.dat", 1, False, []),
        ("root_facade_deny", "README.md", 1, False, []),
    ):
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as blob:
            blob.truncate(size)
        _run(["git", "add", "--", path], env, repo)
        scope = {"allowed": ["assets/**", "*.md"], "protected": [], "allow_large_assets": exemption}
        scope_file.write_text(json.dumps(scope), encoding="utf-8")
        result = _run([sys.executable, "-B", scripts / "bbx_schema.py", "check-staged",
                       "--git-dir", repo / ".git", "--work-tree", repo, "--scope-json", scope_file],
                      env, repo, check=False)
        expected_reason = {"over_2mib_1b_deny": "LARGE_ASSET", "out_of_scope_deny": "OUT_OF_SCOPE",
                           "root_facade_deny": "ROOT_FILE_FENCE"}.get(case)
        matched = result.returncode == 0 if expected else (
            result.returncode != 0 and expected_reason in result.stderr
        )
        record("git_hook", "check_staged_case", {"case": case, "path": path, "size_bytes": size,
                                                  "allow_large_assets": exemption, "exit_code": result.returncode,
                                                  "rc": result.returncode, "passed": matched})
        passed &= matched
        _run(["git", "rm", "--cached", "-f", "--", path], env, repo)
        target.unlink()
    return passed


_PROJECT_OUTBOUND = """\
import json
import sys

sys.path.insert(0, sys.argv[1])
from telemetry_store import append_event, lookup_local_events, to_outbound_allowlist_record

event_id = append_event(**json.load(sys.stdin))
local = lookup_local_events({event_id})[event_id]
print(json.dumps({"local": local, "outbound": to_outbound_allowlist_record(local)}))
"""


def _check_outbound(scripts, scratch, env, record):
    marker = "rehearsal-only raw diagnostic"
    synthetic_key = "sk-rehearsal-fixture-" + uuid.uuid4().hex
    local_path = str(scratch / "local-diagnostic.txt")
    diagnostic = f"{marker} {local_path} {synthetic_key}"
    event = {"component": "plugin_hook", "action": "run_command", "exit_code": 1,
             "is_anomaly": True, "anomaly_type": "TOOL_EXEC_ERROR", "workspace": str(scratch),
             "transcript_path": local_path, "raw_diag": diagnostic}
    result = json.loads(_run([sys.executable, "-B", "-c", _PROJECT_OUTBOUND, scripts],
                             env, scratch, data=json.dumps(event)).stdout)
    local, outbound = result["local"], result["outbound"]
    wire = json.dumps(outbound)
    captured = record("git_hook", "capture_redaction", {"diagnostic": f"Bearer {synthetic_key}"})
    checks = {"raw_diag_local": local["local_only"]["raw_diag"] == diagnostic,
              "no_raw_text": "local_only" not in outbound and marker not in wire,
              "no_local_paths": str(scratch) not in wire,
              "synthetic_credential_absent": synthetic_key not in wire,
              "capture_redacted": captured["redacted"] and REDACTED in captured["payload"]["diagnostic"]
              and synthetic_key not in json.dumps(captured)}
    record("git_hook", "triage_outbound_check", {**checks, "passed": all(checks.values())})
    return all(checks.values())


def check_security(plugin_root, scratch, env, record):
    """Record the real hook, staged-blob and outbound projection results."""
    scratch.mkdir(mode=0o700)
    scripts = plugin_root / "scripts"
    events_dir = Path(env["CODEX_BLACKBOX_LOG_DIR"]) / "events"
    hooks_ok = _check_hooks(scripts, scratch, env, events_dir, record)
    staged_ok = _check_staged(scripts, scratch, env, record)
    outbound_ok = _check_outbound(scripts, scratch, env, record)
    return hooks_ok and staged_ok and outbound_ok
