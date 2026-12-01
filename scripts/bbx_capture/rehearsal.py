"""Run the BBX capture rehearsal against isolated runtime components."""

from collections import Counter
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

from .audit_contract import BUNDLE_SCHEMA, MODE_LIVE_CODEX, MODE_REHEARSAL
from .auditor import audit_bundle
from .capture_schema import CLOSED_PROXY_PROBE, CaptureWriter, loopback_proxy_env, proxy_health_ok, redact_secrets
from .rehearsal_sandbox import (
    Sandbox, configure_codex, fingerprint_host, pollution_evidence, private_bytes, private_json, read_capture_frames,
)
from .rehearsal_security import check_security
from .rehearsal_workers import Workers, write_offline_launcher, write_offline_scenario
from .rehearsal_worktree import Worktree, probe_closed_port, run
from .runtime_contract import contract_provenance, prompt_hashes
from guards.defaults import DEFAULT_BBX_PROXY_HOST, DEFAULT_BBX_PROXY_PORT


_METRICS = """\
import json
import sys

sys.path.insert(0, sys.argv[1])
from telemetry_store import summarize_probe_stats

print(json.dumps(summarize_probe_stats(int(sys.argv[2]))))
"""


_APPROVAL_FACTS = """\
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from guards.pool_approval import ApprovalPolicy

home = Path.home()
policy = ApprovalPolicy(os.environ["CODEX_BLACKBOX_CONFIG_DIR"], home, None, False)
complete = hasattr(policy, "deny_roots")
print(json.dumps({"home": str(home), "deny_roots": sorted(policy.deny_roots(home)) if complete else [],
                  "complete": complete}))
"""


def _host_before(home):
    try:
        return fingerprint_host(home)
    except OSError as error:
        raise RuntimeError("无法在启动前读取宿主日志和 Codex .env 的零污染指纹") from error


def _archive_events(sandbox, plugin_root, env):
    source = sandbox.root / "logs" / "events"
    dest = sandbox.bundle / "events"
    event_count = 0
    for path in sorted(source.glob("*.jsonl")):
        data = path.read_bytes()
        event_count += len(data.splitlines())
        private_bytes(dest / path.name, data)
    result = run([sys.executable, "-B", "-c", _METRICS, plugin_root / "scripts", str(event_count)],
                 env=env, cwd=sandbox.root)
    return event_count, json.loads(result.stdout)


def _approval_facts(sandbox, plugin_root, env):
    result = run([sys.executable, "-B", "-c", _APPROVAL_FACTS, plugin_root], env=env, cwd=sandbox.root)
    facts, redacted = redact_secrets(json.loads(result.stdout))
    return {**facts, "complete": facts["complete"] and not redacted}


@contextmanager
def _proxy_environment(env, *, live_codex):
    if live_codex:
        host = os.environ.get("BBX_PROXY_HOST", DEFAULT_BBX_PROXY_HOST)
        port = os.environ.get("BBX_PROXY_PORT", str(DEFAULT_BBX_PROXY_PORT))
        env.update(BBX_PROXY_HOST=host, BBX_PROXY_PORT=port)
        with socket.create_server((DEFAULT_BBX_PROXY_HOST, 0)) as first:
            closed_port = first.getsockname()[1]
            if str(closed_port) == str(port):
                with socket.create_server((DEFAULT_BBX_PROXY_HOST, 0)) as second:
                    closed_port = second.getsockname()[1]
        yield closed_port
        return

    endpoint = (DEFAULT_BBX_PROXY_HOST, 0)
    with socket.create_server(endpoint) as listener:
        with socket.create_server(endpoint) as closed:
            closed_port = closed.getsockname()[1]
        env.update(BBX_PROXY_HOST=endpoint[0], BBX_PROXY_PORT=str(listener.getsockname()[1]),
                   HTTP_PROXY="http://polluted.invalid:9999")
        yield closed_port


def _read_proxy_env(path, expected):
    """Capture verified assignments while keeping unexpected file content private."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return None
    except UnicodeDecodeError:
        return {}
    expected_lines = {f"{key}={value}" for key, value in expected.items()}
    return expected if len(lines) == len(expected_lines) and set(lines) == expected_lines else {}


def _exercise_proxy(worktree, record, *, live_codex, closed_port):
    env = worktree.env
    host, port = env["BBX_PROXY_HOST"], int(env["BBX_PROXY_PORT"])
    expected_env = loopback_proxy_env(host, port)
    if expected_env is None:
        raise ValueError("BBX_PROXY_HOST 和 BBX_PROXY_PORT 必须指定有效的回环端点")
    evidence = {"host": host, "port": port}
    dotenv = Path(env["CODEX_BLACKBOX_CONFIG_DIR"]) / "codex-home" / ".env"

    def record_worker(layer, event, payload):
        if event == "bbx_probe":
            evidence["open_probe"] = payload
        record(layer, event, payload)

    workers = Workers(worktree, record_worker)
    try:
        if closed_port is not None:
            closed = probe_closed_port(worktree.plugin_root, env, workers.scratch, closed_port)
            evidence["closed_probe"] = closed
            if any(type(closed[key]) is not type(expected) or closed[key] != expected
                   for key, expected in CLOSED_PROXY_PROBE.items()):
                return False
        workers.probe()
        if not proxy_health_ok(evidence.get("open_probe", {}).get("health")):
            return False
        checks = []
        if not live_codex:
            checks.append(workers.run_batch())
        checks.append(workers.review(live_codex=live_codex))
        if not live_codex:
            checks.extend([workers.salvage(), workers.recast()])
            worktree.promote()
            worktree.gc()
            checks.append(worktree.publish())
    finally:
        try:
            evidence["proxy_env"] = _read_proxy_env(dotenv, expected_env)
            record("gateway_net", "proxy_preflight_check", evidence)
        finally:
            workers.stop()
    return all(checks) and evidence["proxy_env"] == expected_env


def _workflow(plugin_root, sandbox, env, record, *, host_home, live_codex, codex_bin):
    root = sandbox.root
    scratch = root / "scratch"
    scenario = scratch / "offline-scenario.json"
    if not live_codex:
        write_offline_scenario(scenario)
    configure_codex(env, source=root / "src", config=root / "cfg", host_home=host_home,
                    live_codex=live_codex, codex_bin=codex_bin, scenario=scenario)
    if not live_codex:
        launcher = scratch / "rehearsal-codex"
        write_offline_launcher(launcher)
        env["BBX_CAPTURE_TARGET_CODEX"] = str(launcher)
    security = check_security(plugin_root, scratch / "security", env, record)
    worktree = Worktree(plugin_root, sandbox, env, record)
    try:
        with _proxy_environment(env, live_codex=live_codex) as closed_port:
            passed = _exercise_proxy(worktree, record, live_codex=live_codex, closed_port=closed_port)
            return security and passed
    finally:
        if not live_codex:
            worktree.archive_ledgers()


def _normalize_for_audit(event, payload):
    data = dict(payload)
    if event == "pre_tool_use":
        if "tool_args" in data and "args" not in data:
            data["args"] = data["tool_args"]
        if "actor_role" in data and "role" not in data:
            data["role"] = data["actor_role"]
    elif event == "blind_review_check":
        if "outside_target" in data:
            data.setdefault("isolated_in_scratch", data["outside_target"])
        if "no_cross_reference" in data:
            data.setdefault("cross_referenced", not data["no_cross_reference"])
        if "target_unchanged" in data:
            data.setdefault("target_dir_unchanged", data["target_unchanged"])
    elif event == "publish_release":
        if "plugin_clean" in data:
            data["plugin_dirty"] = not data["plugin_clean"]
        elif "main_clean" in data:
            data.setdefault("plugin_dirty", not data["main_clean"])
        if "readonly_locked" in data:
            data.setdefault("snapshot_readonly", data["readonly_locked"])
    elif event == "triage_outbound_check":
        if "no_raw_text" in data:
            data.setdefault("zero_raw_text", data["no_raw_text"])
        if "no_local_paths" in data:
            data.setdefault("zero_paths", data["no_local_paths"])
        if "synthetic_credential_absent" in data:
            data.setdefault("zero_secrets", data["synthetic_credential_absent"])
    return data


def run_rehearsal(*, plugin_root: Path, out_dir: Path | None = None, live_codex: bool = False,
                  codex_bin: str = "", strict: bool = True, keep_sandbox: bool = False,
                  run_audit: bool = True) -> dict:
    """Run and optionally audit a rehearsal, leaving a private capture bundle."""
    started = time.monotonic()
    plugin_root = Path(plugin_root).resolve(strict=True)
    host_home = Path.home().resolve()
    before = _host_before(host_home)
    prompts = prompt_hashes(plugin_root, strict=True)
    capture_contract = contract_provenance(plugin_root)
    sandbox = Sandbox.create(host_home, out_dir)
    env = sandbox.environment()
    capture = sandbox.bundle / "capture.jsonl"
    writer = CaptureWriter(capture)
    mode = MODE_LIVE_CODEX if live_codex else MODE_REHEARSAL

    def record(layer, event, payload):
        normalized = _normalize_for_audit(event, payload)
        return writer.write(layer, event, normalized, run_id=normalized.get("run_id") or sandbox.run_id,
                            dispatch_id=normalized.get("dispatch_id"))

    phase_ok = False
    error_message = None
    event_count, metrics = 0, {}
    approval_facts = {}
    try:
        phase_ok = _workflow(plugin_root, sandbox, env, record, host_home=host_home,
                             live_codex=live_codex, codex_bin=codex_bin)
    except subprocess.CalledProcessError as error:
        error_message = f"演练子进程退出码 {error.returncode} ({Path(error.cmd[0]).name})"
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired, KeyError) as error:
        error_message = str(error)
    finally:
        try:
            approval_facts = _approval_facts(sandbox, plugin_root, env)
            event_count, metrics = _archive_events(sandbox, plugin_root, env)
        except (OSError, ValueError, subprocess.SubprocessError):
            phase_ok = False
            error_message = error_message or "无法记录审批策略、归档演练事件或汇总遥测指标"
        finally:
            if not keep_sandbox:
                sandbox.remove()

    try:
        after = fingerprint_host(host_home)
    except OSError:
        after = (None, None)
        error_message = error_message or "无法在清理后读取宿主零污染指纹"
    pollution = pollution_evidence(before, after)
    record("rehearsal", "host_zero_pollution", pollution)
    if error_message:
        record("rehearsal", "workflow_error", {"message": error_message})
    counts = Counter(frame["layer"] for frame in read_capture_frames(capture))
    summary = {"duration_ms": round((time.monotonic() - started) * 1000), "event_count": event_count,
               "metrics": metrics, "layer_counts": dict(counts), "passed": phase_ok and pollution["clean"]}
    record("rehearsal", "summary", summary)
    manifest = {"schema": BUNDLE_SCHEMA, "mode": mode, "run_id": sandbox.run_id, "plugin_root": str(plugin_root),
                "capture_log": "capture.jsonl", "artifacts_dir": "artifacts", "events_dir": "events",
                "capture_contract": capture_contract, "approval_policy": approval_facts, "expected_prompts": prompts,
                "host_zero_pollution": pollution, "summary": summary,
                "sandbox_meta": {"root": str(sandbox.root), "home": env["HOME"],
                                 "config_dir": env["CODEX_BLACKBOX_CONFIG_DIR"],
                                 "log_dir": env["CODEX_BLACKBOX_LOG_DIR"], "kept": keep_sandbox}}
    private_json(sandbox.bundle / "manifest.json", manifest)
    report, audit_code = audit_bundle(sandbox.bundle, out_dir=sandbox.bundle, strict=strict) if run_audit else (None, 0)
    return {"bundle_dir": str(sandbox.bundle), "manifest": manifest, "report": report,
            "exit_code": audit_code or int(not summary["passed"])}


def run_cli(args) -> int:
    result = run_rehearsal(plugin_root=args.plugin_root, out_dir=args.out_dir, live_codex=args.live_codex,
                           codex_bin=args.codex_bin, strict=args.strict, keep_sandbox=args.keep_sandbox)
    print(f"演练产物 {result['bundle_dir']}")
    print("总状态 通过" if result["exit_code"] == 0 else "总状态 失败")
    for group in result["report"]["groups"]:
        summary_text = ", ".join(f"{key}={value}" for key, value in group["counts"].items())
        print(f"{group['title']} [{group['status']}] {summary_text}")
    return result["exit_code"]
