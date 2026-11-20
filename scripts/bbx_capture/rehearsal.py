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
            for role, name in (("worker", "WORKER_AGENTS.md"), ("reviewer", "REVIEWER_PROMPT.md"))}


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
                checks.append(worktree.publish())
            return all(checks)
        finally:
            workers.stop()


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
        return writer.write(layer, event, payload, run_id=sandbox.run_id, dispatch_id=payload.get("dispatch_id"))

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
    report = audit_bundle(sandbox.bundle, out_dir=sandbox.bundle, strict=strict) if audit_bundle else None
    audit_code = report.get("exit_code", 0) if report is not None else 0
    return {"bundle_dir": str(sandbox.bundle), "manifest": manifest, "report": report,
            "exit_code": audit_code or int(not summary["passed"])}


def run_cli(args) -> int:
    result = run_rehearsal(plugin_root=args.plugin_root, out_dir=args.out_dir, live_codex=args.live_codex,
                           codex_bin=args.codex_bin, strict=args.strict, keep_sandbox=args.keep_sandbox)
    print(f"演练产物 {result['bundle_dir']}")
    print("总状态 通过" if result["exit_code"] == 0 else "总状态 失败")
    report = result["report"] or {}
    groups = report.get("groups", result["manifest"]["summary"]["layer_counts"])
    for group, counts in groups.items():
        if isinstance(counts, dict):
            counts = ", ".join(f"{key}={value}" for key, value in counts.items())
        print(f"{group} {counts}")
    return result["exit_code"]
