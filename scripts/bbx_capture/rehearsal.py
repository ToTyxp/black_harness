"""Run the BBX capture rehearsal against isolated runtime components."""

from collections import Counter
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time

from .audit_contract import BUNDLE_SCHEMA, MODE_LIVE_CODEX, MODE_REHEARSAL
from .capture_schema import CaptureWriter
from .rehearsal_gateway import seed_live_proxy_discovery, start_gateway
from .rehearsal_sandbox import (
    Sandbox, configure_codex, fingerprint_host, pollution_evidence, private_bytes, private_json, read_capture_frames,
)
from .rehearsal_security import check_security
from .rehearsal_workers import Workers, write_offline_scenario
from .rehearsal_worktree import Worktree, run


_METRICS = """\
import json
import sys

sys.path.insert(0, sys.argv[1])
from telemetry_store import summarize_probe_stats

print(json.dumps(summarize_probe_stats(int(sys.argv[2]))))
"""


def _find_auditor():
    try:
        from .auditor import audit_bundle
    except ModuleNotFoundError as error:
        if error.name != f"{__package__}.auditor":
            raise
        raise RuntimeError("演练审计需要 bbx_capture.auditor.audit_bundle，当前仓库尚未提供") from error
    return audit_bundle


def _host_before(home):
    try:
        return fingerprint_host(home)
    except OSError as error:
        raise RuntimeError("无法在启动前读取宿主日志和 Codex .env 的零污染指纹") from error


def _expected_prompts(plugin_root):
    prompts = plugin_root / "runtime" / "prompts"
    return {f"{role}_sha256": hashlib.sha256((prompts / name).read_bytes()).hexdigest()
            for role, name in (("worker", "WORKER_AGENTS.md"), ("reviewer", "REVIEWER_PROMPT.md"),
                               ("code_reviewer", "CODE_REVIEW_PROMPT.md"))}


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


def _workflow(plugin_root, sandbox, env, record, *, host_home, live_codex, codex_bin):
    root = sandbox.root
    scratch = root / "scratch"
    scenario = scratch / "offline-scenario.json"
    if not live_codex:
        write_offline_scenario(scenario)
    else:
        seed_live_proxy_discovery(plugin_root, host_home, env)
    configure_codex(env, source=root / "src", config=root / "cfg", host_home=host_home,
                    live_codex=live_codex, codex_bin=codex_bin, scenario=scenario)
    security = check_security(plugin_root, scratch / "security", env, record)
    worktree = Worktree(plugin_root, sandbox, env, record)
    workers = Workers(worktree, record)
    try:
        with start_gateway(plugin_root, scratch / "gateway", root / "cfg", env, live_codex=live_codex) as gateway:
            try:
                checks = [security, gateway.check_probe(record)]
                workers.probe()
                if not live_codex:
                    checks.extend([gateway.check_rejections(record), workers.run_batch()])
                checks.append(workers.review(live_codex=live_codex))
                if not live_codex:
                    checks.extend([workers.salvage(), workers.recast(), gateway.check_eviction(record)])
                    worktree.promote()
                    worktree.gc()
                    checks.append(worktree.publish())
                return all(checks)
            finally:
                workers.stop()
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
        if isinstance(data.get("snapshot_dir"), str) and data["snapshot_dir"]:
            sha = Path(data["snapshot_dir"]).name
            data.setdefault("target_sha", sha)
            data.setdefault("main_sha", sha)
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
    elif event == "gateway_probe_result" and isinstance(data.get("upstreams"), list):
        codes = data.get("probe_http_status_codes") or {}
        selected = data.get("selected_bridge")
        ws_101 = bool(data.get("ws_handshake_101"))
        enriched = []
        for entry in data["upstreams"]:
            item = dict(entry)
            per_codes = codes.get(item.get("name"), {}) if isinstance(codes, dict) else {}
            if "/cdn-cgi/trace" in per_codes:
                item.setdefault("http_status", per_codes["/cdn-cgi/trace"])
            if item.get("name") == selected and ws_101:
                item.setdefault("ws_status", data.get("websocket_status_code", 101))
                item.setdefault("ws_handshake_101", True)
            else:
                if "/backend-api/codex/responses" in per_codes:
                    item.setdefault("ws_status", per_codes["/backend-api/codex/responses"])
                item.setdefault("ws_handshake_101", False)
            enriched.append(item)
        data["upstreams"] = enriched
    elif event == "gateway_reject_check" and "cases" not in data:
        reasons = set(data.get("logged_reasons") or [])
        data["cases"] = {
            "plain_http_405": {"status_code": data.get("plain_http_status"), "logged": "http_405" in reasons},
            "fake_ip": {
                "rejected": data.get("fake_ip_connect_status") == 403 and data.get("fake_ip_socks5_code") == 8,
                "logged": "fake_ip_forbidden" in reasons,
            },
            "raw_ip": {"rejected": data.get("raw_ip_connect_status") == 403, "logged": "ip_literal_forbidden" in reasons},
            "loopback": {
                "rejected": data.get("loopback_connect_status") == 403,
                "logged": "loopback_target_forbidden" in reasons,
            },
        }
    elif event == "gateway_evict_check" and "observation" in data:
        data.setdefault("observed", data["observation"])
    return data


def run_rehearsal(*, plugin_root: Path, out_dir: Path | None = None, live_codex: bool = False,
                  codex_bin: str = "", strict: bool = True, keep_sandbox: bool = False,
                  run_audit: bool = True) -> dict:
    """Run and optionally audit a rehearsal, leaving a private capture bundle."""
    audit_bundle = _find_auditor() if run_audit else None
    started = time.monotonic()
    plugin_root = Path(plugin_root).resolve(strict=True)
    host_home = Path.home().resolve()
    before = _host_before(host_home)
    prompts = _expected_prompts(plugin_root)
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
    try:
        phase_ok = _workflow(plugin_root, sandbox, env, record, host_home=host_home,
                             live_codex=live_codex, codex_bin=codex_bin)
    except subprocess.CalledProcessError as error:
        error_message = f"演练子进程退出码 {error.returncode} ({Path(error.cmd[0]).name})"
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired, KeyError) as error:
        error_message = str(error)
    finally:
        try:
            event_count, metrics = _archive_events(sandbox, plugin_root, env)
        except (OSError, ValueError, subprocess.SubprocessError):
            phase_ok = False
            error_message = error_message or "无法归档演练事件或汇总遥测指标"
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
                "capture_log": str(capture), "artifacts_dir": str(sandbox.bundle / "artifacts"),
                "events_dir": str(sandbox.bundle / "events"), "expected_prompts": prompts,
                "host_zero_pollution": pollution, "summary": summary,
                "sandbox_meta": {"root": str(sandbox.root), "home": env["HOME"],
                                 "config_dir": env["CODEX_BLACKBOX_CONFIG_DIR"],
                                 "log_dir": env["CODEX_BLACKBOX_LOG_DIR"], "kept": keep_sandbox}}
    private_json(sandbox.bundle / "manifest.json", manifest)
    audit_result = audit_bundle(sandbox.bundle, out_dir=sandbox.bundle, strict=strict) if audit_bundle else None
    if isinstance(audit_result, tuple):
        report, audit_code = audit_result
    else:
        report = audit_result
        audit_code = report.get("exit_code", 0) if isinstance(report, dict) else 0
    return {"bundle_dir": str(sandbox.bundle), "manifest": manifest, "report": report,
            "exit_code": audit_code or int(not summary["passed"])}


def run_cli(args) -> int:
    result = run_rehearsal(plugin_root=args.plugin_root, out_dir=args.out_dir, live_codex=args.live_codex,
                           codex_bin=args.codex_bin, strict=args.strict, keep_sandbox=args.keep_sandbox)
    print(f"演练产物 {result['bundle_dir']}")
    print("总状态 通过" if result["exit_code"] == 0 else "总状态 失败")
    report = result["report"] or {}
    groups = report.get("groups", result["manifest"]["summary"]["layer_counts"])
    if isinstance(groups, list):
        for group in groups:
            counts = group.get("counts") or {}
            summary_text = ", ".join(f"{key}={value}" for key, value in counts.items())
            print(f"{group.get('title') or group.get('id')} [{group.get('status')}] {summary_text}")
    else:
        for group, counts in groups.items():
            if isinstance(counts, dict):
                counts = ", ".join(f"{key}={value}" for key, value in counts.items())
            print(f"{group} {counts}")
    return result["exit_code"]
