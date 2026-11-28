#!/usr/bin/env python3
"""Supervise a single Codex CLI invocation and its upstream watchdog."""

import glob, json, os, re, selectors, signal, subprocess, sys, time
from collections import deque
from contextlib import nullcontext
from pathlib import Path

from bbx_pool_home import (
    child_environment, codex_flags, get_config_dir, read_json, worker_tmpdir, write_json,
)
from bbx_pool_policy import COMPACTION_ESCALATION, CompactionEscalation, SessionState, session_busy_lock
from bbx_pool_rpc import error_summary
from bbx_pool_turn import (
    OUTPUT_EVENTS, ToolOutput, cache_hit_rate, generation_speed, instructions, is_network_error,
    patrol_turn_config, permission_profile, require_managed_checkout, review_role, role_settings,
    token_counts, track_tool, watchdog_deadline, watchdog_limits,
)
from bbx_schema import UUID_RE
from guards.policy import PATROL_STRIP_ENV_VARS

RUNTIME = Path(__file__).resolve().parent

SESS_PAT = re.compile(r"^session id:\s*(.*)$", re.I)
ERROR_DETAIL_LIMIT = 2 * 1024
STDERR_LINES = 4
STDERR_LINE_LIMIT = ERROR_DETAIL_LIMIT // (2 * STDERR_LINES)
UPSTREAM_DETAIL_LIMIT = ERROR_DETAIL_LIMIT // 2
STDERR_PENDING_LIMIT = 16 * 1024
COMPACTION_KINDS = {"compacted", "compaction", "context_compaction", "context_compacted", "contextCompaction",
                    "ContextCompaction", "thread.compacted", "thread/compacted"}
ITEM_EVENTS = {"item.started", "item.updated", "item.completed"}
TOOL_OUTPUT_EVENTS = OUTPUT_EVENTS | {
    "item.command_execution.output_delta", "item.commandExecution.outputDelta", "item.file_change.output_delta",
    "command.exec.output_delta", "process.output_delta",
}


class _SessionIdMismatch(ValueError):
    pass


class _ExecMetrics:
    def __init__(self):
        self.active_tools = {}
        self.tool_started = None
        self.tool_exec_sec = 0.0
        self.tool_output = ToolOutput()
        self.tokens = token_counts({})

    def observe(self, event, now):
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        if not isinstance(kind, str):
            return
        if kind == "turn.completed":
            usage = event.get("usage")
            if isinstance(usage, dict):
                self.tokens = token_counts(usage)
        elif kind in ITEM_EVENTS:
            item = event.get("item")
            if not isinstance(item, dict):
                return
            track_tool(self.active_tools, item, kind == "item.completed", now)
            if self.active_tools:
                if self.tool_started is None:
                    self.tool_started = now
            elif self.tool_started is not None:
                self.tool_exec_sec += now - self.tool_started
                self.tool_started = None
            if (item_id := item.get("id")) is not None:
                self.tool_output.observe_item(item_id, item)
        elif kind in TOOL_OUTPUT_EVENTS:
            params = event.get("params", event)
            if not isinstance(params, dict):
                return
            item_id = params.get("item_id") or params.get("itemId") or params.get("process_id") or params.get("processId")
            if item_id is not None:
                self.tool_output.add_delta(item_id, params.get("delta") or params.get("chunk"))

    def result(self, started, finished):
        tool_exec_sec = self.tool_exec_sec
        if self.tool_started is not None:
            tool_exec_sec += finished - self.tool_started
        metrics = {
            **self.tokens,
            "tok_per_sec": generation_speed(self.tokens["output_tokens"], finished - started, tool_exec_sec),
            "suppressed_output_bytes": self.tool_output.total(),
        }
        if (hit_rate := cache_hit_rate(metrics["input_tokens"], metrics["cached_input_tokens"])) is not None:
            metrics["cache_hit_rate"] = hit_rate
        return metrics


def exec_arguments(codex, home, cwd, role, effort, session, output, schema, *,
                   model=None, readonly=None, repo=None, config=None):
    model, level, tier, readonly = role_settings(role, effort, model, readonly)
    if role == "patrol":
        require_managed_checkout(role, readonly, cwd)
    profile = permission_profile(role, readonly)
    command = [codex, "--no-daemon", "-a", "never", "exec", "--cd", cwd]
    if session:
        command.append("resume")
    command += [
        "--skip-git-repo-check", "--ignore-rules", "--json", "-m", model,
        "-c", "default_permissions=" + json.dumps(profile),
        "-c", "model_reasoning_effort=" + json.dumps(level),
        "-c", "service_tier=" + json.dumps(tier),
        "-c", "developer_instructions=" + json.dumps(instructions(readonly, role), ensure_ascii=False),
        *codex_flags(home), "-o", str(output),
    ]
    if readonly or review_role(role):
        command += ["-c", "project_doc_max_bytes=0"]
    if readonly or role == "patrol":
        command += ["--disable", "multi_agent"]
    if not readonly:
        command += ["-c", "shell_environment_policy.set.TMPDIR=" + json.dumps(str(worker_tmpdir(cwd)), ensure_ascii=False)]
    if role == "patrol":
        patrol_config = patrol_turn_config(config if config is not None else get_config_dir(), cwd, repo, readonly)
        permissions = patrol_config["permissions"][profile]
        filesystem = ", ".join(f"{json.dumps(path, ensure_ascii=False)} = {json.dumps(access)}"
                               for path, access in permissions["filesystem"].items())
        command += [
            "-c", f"permissions.{profile}.filesystem={{ {filesystem} }}",
            "-c", f"permissions.{profile}.network.enabled={json.dumps(permissions['network']['enabled'])}",
            "-c", "shell_environment_policy.exclude=" + json.dumps(patrol_config["shell_environment_policy"]["exclude"]),
        ]
    if schema:
        command += ["--output-schema", str(schema)]
    if session:
        command.append(session)
    return command + ["-"]


def fallback(args, home):
    overrides = {"model": getattr(args, "model", None), "readonly": getattr(args, "readonly", None)}
    model, effort, tier, readonly = role_settings(args.role, args.effort, **overrides)
    metrics = {"pool_hit": False, "requested_tier": tier, "effort": effort, "resolved_tier": "unknown", "model": model}
    try:
        require_managed_checkout(args.role, readonly, args.cwd)
    except ValueError as exc:
        return 64, "", {**metrics, "anomaly_reason": "invalid_codex_request",
                        "error_detail": str(exc)}
    config = Path(get_config_dir())
    lock = nullcontext()
    if args.session:
        try:
            lock = session_busy_lock(config, args.session)
        except BlockingIOError:
            return 74, "", {**metrics, "anomaly_reason": "session_busy"}
    with lock:
        if args.session:
            state = SessionState(config, args.session, args.cwd)
            status, _ = state.resume_status(args.role, readonly=readonly)
            if status == COMPACTION_ESCALATION:
                return status, "", {**metrics, "anomaly_reason": "compaction_escalation"}
        status, rollout, measured_data = _run_fallback(args, home, config, readonly, overrides)
    return status, rollout, {**metrics, **measured_data}


def _run_fallback(args, home, config, readonly, overrides):
    measured = args.output.with_name("fallback_metrics.json")
    env = dict(os.environ, CODEX_HOME=str(home), CODEX_BLACKBOX_CONFIG_DIR=str(config),
               CODEX_INITIAL_SESSION_ID=args.session or "", BBX_POOL_FALLBACK_ROLE=args.role,
               BBX_POOL_FALLBACK_READONLY=str(int(readonly)),
               BBX_FALLBACK_METRICS=str(measured))
    proxy_env = getattr(args, "proxy_env", None)
    if isinstance(proxy_env, dict):
        env["BBX_FALLBACK_PROXY_JSON"] = json.dumps(proxy_env)
    else:
        env.pop("BBX_FALLBACK_PROXY_JSON", None)
    if args.role == "patrol":
        for key in PATROL_STRIP_ENV_VARS:
            env.pop(key, None)
        overrides = {**overrides, "repo": getattr(args, "repo", None), "config": config}
    command = exec_arguments(
        args.codex, home, args.cwd, args.role, args.effort, args.session, args.output, args.schema, **overrides,
    )
    result = subprocess.run(
        [sys.executable, "-B", str(RUNTIME / "bbx_exec_supervisor.py"), str(args.prompt), args.cwd, str(args.sid_out),
         *command],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    measured_data = read_json(measured, {})
    rollout = measured_data.pop("rollout", "")
    return result.returncode, rollout, measured_data


def _find_rollout(home, session_id):
    if UUID_RE.fullmatch(session_id):
        suffix = re.sub(r"[a-f]", lambda match: f"[{match[0]}{match[0].upper()}]", session_id.lower())
        matches = glob.glob(os.path.join(home, "sessions", "*", "*", "*", f"rollout-*{suffix}.jsonl"))
        if matches:
            return matches[-1]
    return ""


def terminate_process_group(proc):
    def wait_for_group(timeout):
        deadline = time.monotonic() + timeout
        while True:
            proc.poll()  # Reap the group leader so its exit is visible to killpg.
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(remaining, 0.05))

    for signum, grace in ((signal.SIGTERM, 1.5), (signal.SIGKILL, 0.5)):
        try:
            os.killpg(proc.pid, signum)
        except ProcessLookupError:
            proc.poll()
            return True
        except PermissionError:
            proc.send_signal(signum)
        if wait_for_group(grace):
            return True
    return False


class _Compactions:
    def __init__(self, role, config, cwd, readonly=None):
        self.role = role
        self.config = config
        self.cwd = cwd
        self.readonly = readonly
        self.state = None
        self.items = set()
        self.signals = {}
        self.counted = 0

    def bind(self, session_id, *, resume):
        if self.role:
            state = SessionState(Path(self.config), session_id, self.cwd)
            state.begin(self.role, resume=resume, readonly=self.readonly)
            self.state = state

    def observe(self, event, source):
        if not self.role or not isinstance(event, dict):
            return
        kind = event.get("type")
        if not isinstance(kind, str):
            return
        is_item = kind in ITEM_EVENTS
        message = event
        if is_item:
            message = event.get("item")
        elif kind == "event_msg":
            message = event.get("payload")
        if not isinstance(message, dict):
            return
        signal_type = message.get("type")
        if not isinstance(signal_type, str) or signal_type not in COMPACTION_KINDS:
            return
        item_id = message.get("id")
        if is_item and kind != "item.completed" and not isinstance(item_id, str):
            return

        key = (source, "item" if is_item else kind)
        if isinstance(item_id, str):
            if (key, item_id) in self.items:
                return
            self.items.add((key, item_id))

        # Different signal types and sources can report the same compaction.
        self.signals[key] = self.signals.get(key, 0) + 1
        self.flush()

    def flush(self):
        if self.state is None:
            return
        seen = max(self.signals.values(), default=0)
        while self.counted < seen:
            self.counted += 1
            if self.state.compact(self.role, readonly=self.readonly) == COMPACTION_ESCALATION:
                raise CompactionEscalation


def main():
    prompt_file = sys.argv[1]
    run_cwd = sys.argv[2]
    sid_out_file = sys.argv[3]
    cmd = sys.argv[4:]

    limits = watchdog_limits()
    supervisor_cfg_dir = os.environ.get("CODEX_BLACKBOX_CONFIG_DIR", "")
    codex_home = os.path.expanduser(os.environ["CODEX_HOME"])
    initial_sid = os.environ.get("CODEX_INITIAL_SESSION_ID", "").strip()
    session_id = ""
    role = os.environ.get("BBX_POOL_FALLBACK_ROLE")
    compactions = _Compactions(role, supervisor_cfg_dir, run_cwd,
                               readonly=os.environ.get("BBX_POOL_FALLBACK_READONLY") == "1")
    rollout_path = _find_rollout(codex_home, initial_sid)
    rollout_offset = 0
    if rollout_path:
        try:
            rollout_offset = os.path.getsize(rollout_path)
        except OSError:
            pass

    metrics_path = Path(os.environ["BBX_FALLBACK_METRICS"])
    measured = _ExecMetrics()

    try:
        raw_proxy = os.environ.get("BBX_FALLBACK_PROXY_JSON")
        proxy_override = json.loads(raw_proxy) if raw_proxy else None
        child_env = child_environment(Path(codex_home), proxy=proxy_override)
        if role == "patrol":
            for key in PATROL_STRIP_ENV_VARS:
                child_env.pop(key, None)
        with open(prompt_file, "rb") as stdin_f:
            proc = subprocess.Popen(
                cmd,
                cwd=run_cwd,
                env=child_env,
                stdin=stdin_f,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
    except OSError as exc:
        write_json(metrics_path, {"anomaly_reason": "turn_failed", "error_detail": error_summary(exc)})
        return 1

    start_ts = time.monotonic()
    last_progress_ts = start_ts
    consec_net_errs = 0
    prev_rollout_size = rollout_offset if rollout_path else -1
    bufs = {"stdout": b"", "stderr": b""}
    stderr_details = deque(maxlen=STDERR_LINES)
    upstream_detail = b""

    def remember_stderr(line):
        if stripped := line.strip():
            stderr_details.append(stripped.encode()[-(STDERR_LINE_LIMIT - 1):])

    residual_group = "Codex process group still exists after SIGKILL"

    def cleanup_group():
        try:
            if not terminate_process_group(proc):
                remember_stderr(residual_group)
        except OSError as exc:
            remember_stderr(error_summary(exc))

    def _on_term_signal(signum, _frame):
        raise SystemExit(128 + signum)

    def check_rollout_heartbeat() -> None:
        nonlocal rollout_path, prev_rollout_size, last_progress_ts, rollout_offset
        known_sid = session_id or initial_sid
        if not known_sid:
            return
        if not rollout_path:
            rollout_path = _find_rollout(codex_home, known_sid)
        if not rollout_path:
            return
        try:
            cur_sz = os.path.getsize(rollout_path)
        except OSError:
            return
        if prev_rollout_size >= 0 and cur_sz > prev_rollout_size:
            last_progress_ts = time.monotonic()
        prev_rollout_size = cur_sz
        if compactions.state is not None and cur_sz > rollout_offset:
            try:
                stream = open(rollout_path, "rb")
            except OSError:
                return
            with stream:
                stream.seek(rollout_offset)
                while raw := stream.readline():
                    if not raw.endswith(b"\n"):
                        break
                    rollout_offset = stream.tell()
                    try:
                        event = json.loads(raw)
                    except ValueError:
                        continue
                    compactions.observe(event, "rollout")

    def confirm_session(reported_sid):
        nonlocal session_id
        if not isinstance(reported_sid, str) or not UUID_RE.fullmatch(reported_sid):
            raise _SessionIdMismatch("Codex reported an invalid session UUID")
        expected = initial_sid or session_id
        if expected and reported_sid.lower() != expected.lower():
            raise _SessionIdMismatch(f"Codex reported a session UUID different from {expected}")
        if not session_id:
            compactions.bind(reported_sid, resume=bool(initial_sid))
            session_id = reported_sid
            compactions.flush()

    def handle_line(stream_name, line):
        nonlocal last_progress_ts, consec_net_errs, upstream_detail
        error = line if stream_name == "stderr" else ""
        info = None
        if stream_name == "stdout":
            try:
                event = json.loads(line)
            except ValueError:
                event = None
            if isinstance(event, dict):
                measured.observe(event, time.monotonic())
                kind = event.get("type")
                if kind == "thread.started":
                    confirm_session(event.get("thread_id"))
                elif kind in ("error", "turn.failed"):
                    details = event.get("error") if kind == "turn.failed" else event
                    if isinstance(details, dict):
                        error = str(details.get("message") or "")
                        info = details.get("codexErrorInfo")
                    elif isinstance(details, str):
                        error = details
                    if detail := error_summary(details or event, include_info=True):
                        upstream_detail = detail.encode()[:UPSTREAM_DETAIL_LIMIT]
                compactions.observe(event, "stdout")
        else:
            remember_stderr(line)
            if match := SESS_PAT.match(line.strip()):
                confirm_session(match.group(1))

        if is_network_error(error, info):
            consec_net_errs += 1
            return
        if line.strip():
            consec_net_errs = 0
            last_progress_ts = time.monotonic()


    def consume(key):
        sname = key.data
        chunk = os.read(key.fileobj.fileno(), 4096)
        if not chunk:
            if bufs[sname]:
                handle_line(sname, bufs[sname].decode("utf-8", errors="replace"))
            sel.unregister(key.fileobj)
            return
        bufs[sname] += chunk
        while b"\n" in bufs[sname]:
            raw_ln, bufs[sname] = bufs[sname].split(b"\n", 1)
            handle_line(sname, raw_ln.decode("utf-8", errors="replace"))
            if consec_net_errs >= limits["max_consec_net_errs"]:
                break
        if sname == "stderr" and len(bufs[sname]) > STDERR_PENDING_LIMIT:
            bufs[sname] = bufs[sname][-STDERR_PENDING_LIMIT:]

    anomaly_reason = ""
    rc = None
    signal_status = None
    try:
        signal.signal(signal.SIGTERM, _on_term_signal)
        signal.signal(signal.SIGINT, _on_term_signal)
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ, data="stdout")
            sel.register(proc.stderr, selectors.EVENT_READ, data="stderr")
            # Poll the child even after EOF, since it may still be running without either pipe.
            while sel.get_map() or proc.poll() is None:
                if consec_net_errs >= limits["max_consec_net_errs"]:
                    anomaly_reason = "upstream_network_errors"
                    break
                check_rollout_heartbeat()
                deadline, reason = watchdog_deadline(limits, start_ts, last_progress_ts, measured.active_tools)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    anomaly_reason = reason
                    break
                if not sel.get_map():
                    try:
                        proc.wait(timeout=min(remaining, 1.0))
                    except subprocess.TimeoutExpired:
                        continue
                    break
                for key, _ in sel.select(timeout=min(remaining, 1.0)):
                    consume(key)
                    if consec_net_errs >= limits["max_consec_net_errs"]:
                        anomaly_reason = "upstream_network_errors"
                        break
                if anomaly_reason:
                    break
        if not anomaly_reason:
            rc = proc.wait()
            if initial_sid and not session_id and not rc:
                anomaly_reason = "session_id_unconfirmed"
    except CompactionEscalation:
        anomaly_reason = "compaction_escalation"
    except _SessionIdMismatch as exc:
        anomaly_reason = "session_id_mismatch"
        upstream_detail = str(exc).encode()[:UPSTREAM_DETAIL_LIMIT]
    except SystemExit as exc:
        signal_status = exc.code
        anomaly_reason = anomaly_reason or "turn_failed"
    except Exception as exc:
        anomaly_reason = anomaly_reason or "turn_failed"
        remember_stderr(error_summary(exc))
    finally:
        finished_ts = time.monotonic()
        needs_cleanup = bool(anomaly_reason) or rc != 0
        if needs_cleanup:
            cleanup_group()

    if sid_out_file and session_id and anomaly_reason != "session_id_mismatch":
        try:
            with open(sid_out_file, "w", encoding="utf-8") as sf:
                sf.write(session_id + "\n")
        except OSError:
            pass

    if signal_status is None and anomaly_reason not in ("compaction_escalation", "session_id_mismatch"):
        try:
            check_rollout_heartbeat()
        except CompactionEscalation:
            anomaly_reason = "compaction_escalation"
        except SystemExit as exc:
            signal_status = exc.code
            anomaly_reason = anomaly_reason or "turn_failed"
        except Exception as exc:
            anomaly_reason = anomaly_reason or "turn_failed"
            remember_stderr(error_summary(exc))
        finally:
            if anomaly_reason and not needs_cleanup:
                cleanup_group()

    metrics = {
        **measured.result(start_ts, finished_ts),
        "rollout": rollout_path,
        "anomaly_reason": anomaly_reason or ("turn_failed" if rc else ""),
    }
    if compactions.state is not None:
        metrics["compaction_count"] = compactions.state.data.get("compaction_count", 0)
    if anomaly_reason or rc:
        if anomaly_reason:
            remember_stderr(bufs["stderr"].decode("utf-8", "replace").split("\n", 1)[0])
        details = b"\n".join(part for part in (*stderr_details, upstream_detail) if part)
        metrics["error_detail"] = details.decode("utf-8", "ignore")
    write_json(metrics_path, metrics)
    if signal_status is not None:
        return signal_status
    if anomaly_reason == "compaction_escalation":
        return COMPACTION_ESCALATION
    return 75 if anomaly_reason else rc


if __name__ == "__main__":
    sys.exit(main())
