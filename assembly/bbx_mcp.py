#!/usr/bin/env python3
"""Serve the shared BBX tool contract over newline-delimited Stdio JSON-RPC."""

from __future__ import annotations

import argparse
import ast
from functools import partial
import os
from pathlib import Path
import select
import selectors
import signal
import subprocess
import sys
from threading import Event, Lock, Thread, current_thread
from time import monotonic, sleep
from typing import Any, Callable

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from assembly.container import record_rejection
from contracts.cli.cli_contract import (
    CLI_CONTRACT_VERSION,
    MCP_CALL_TIMEOUT_SEC as _TIMEOUT_SECONDS,
    MCP_CHILD_TERM_GRACE_SEC,
    MCP_IO_POLL_SEC,
    MCP_OUTPUT_LIMIT_BYTES as _OUTPUT_LIMIT,
    MCP_PREVIEW_BYTES as _PREVIEW_BYTES,
    MCP_SHUTDOWN_GRACE_SEC,
    bind_mcp_workspace,
    build_mcp_tool_schemas,
    mcp_args_to_cli_argv,
    subcommand_from_mcp_tool,
)
from contracts.policies.model_policy import get_pool_policy
from contracts.primitives.json_strict import dumps_strict, load_json_strict, loads_strict
from contracts.primitives.runtime_env import (
    anchor_runtime_paths, expand_host_path, resolve_releases_dir, resolve_runtime_bin_override,
)
from contracts.primitives.text_budget import clip_utf8, clip_utf8_edges
from vocab import COMMIT_OID_RE, BbxError

_ROOT = Path(__file__).resolve().parents[1]
_FRAME_LIMIT = _OUTPUT_LIMIT
_MAX_CALLS = get_pool_policy().max_active_turns
_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


def _is_installed_runtime(root: Path) -> bool:
    releases = root.parent.parent
    return root.name == "bbx-runtime" and (
        releases.name == "releases"
        or COMMIT_OID_RE.fullmatch(root.parent.name) is not None
        or (releases / "current").is_symlink()
    )


def _supports_bridge_handover(entry: Path) -> bool:
    return any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "add_argument"
        and any(isinstance(arg, ast.Constant) and arg.value == "--protocol-version" for arg in node.args)
        for node in ast.walk(ast.parse(entry.read_bytes()))
    )


def _runtime_bin() -> Path:
    if override := resolve_runtime_bin_override():
        candidate = expand_host_path(override)
    else:
        root = _ROOT
        releases = root.parent.parent
        if _is_installed_runtime(root):
            candidate = releases / "current" / "bbx-runtime" / "bin" / "bbx"
        else:
            current = resolve_releases_dir() / "current" / "bbx-runtime" / "bin" / "bbx"
            sibling = root / "bin" / "bbx"
            if current.is_file():
                candidate = current
            elif sibling.is_file():
                candidate = sibling
            else:
                candidate = Path(__file__).resolve().with_name("bbx_cli.py")
    target = candidate.resolve(strict=True)
    if not target.is_file():
        raise ValueError(f"BBX runtime entry is not a file: {target}")
    return target


def _read_contract_version(target: Path) -> str | None:
    contract = target.parent.parent / "contracts" / "cli" / "cli_contract.py"
    if not contract.is_file():
        return None
    for node in ast.parse(contract.read_bytes()).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(name, ast.Name) and name.id == "CLI_CONTRACT_VERSION" for name in node.targets
        ) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            return node.value.value
    return None


def _stop_child(child: subprocess.Popen) -> None:
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except ProcessLookupError:
        child.terminate()
    deadline = monotonic() + MCP_CHILD_TERM_GRACE_SEC
    try:
        child.wait(timeout=MCP_CHILD_TERM_GRACE_SEC)
    except subprocess.TimeoutExpired:
        pass
    else:
        # The group can outlive its leader while a descendant is still running.
        try:
            os.killpg(child.pid, 0)
        except ProcessLookupError:
            return
        sleep(max(0, deadline - monotonic()))
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        child.kill()
    child.wait()


class _OutputLimitExceeded(Exception):
    pass


def _capture(
    target: Path, argv: list[str], payload: str | None, cancelled: Event, deadline: float,
) -> tuple[int, str, str]:
    if cancelled.is_set():
        raise ValueError("BBX tool call cancelled")
    command = [str(target)]
    if target.suffix == ".py" or not os.access(target, os.X_OK):
        command = [sys.executable, "-B", str(target)]
    pending = memoryview(payload.encode("utf-8") if payload is not None else b"")
    stdout, stderr, stderr_tail = bytearray(), bytearray(), bytearray()
    stderr_size = stderr_lines = 0
    with subprocess.Popen(
        [*command, *argv],
        stdin=subprocess.PIPE if payload is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8", "BBX_OUTPUT_PROFILE": "mcp"},
        start_new_session=True,
    ) as child, selectors.DefaultSelector() as selector:
        try:
            selector.register(child.stdout, selectors.EVENT_READ, stdout)
            selector.register(child.stderr, selectors.EVENT_READ, stderr)
            if child.stdin is not None:
                if pending:
                    os.set_blocking(child.stdin.fileno(), False)
                    selector.register(child.stdin, selectors.EVENT_WRITE)
                else:
                    child.stdin.close()

            while True:
                if cancelled.is_set():
                    raise ValueError("BBX tool call cancelled")
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise ValueError(f"BBX tool call timed out after {_TIMEOUT_SECONDS} seconds")
                if not selector.get_map():
                    code = child.poll()
                    if code is not None:
                        break
                    cancelled.wait(min(remaining, MCP_IO_POLL_SEC))
                    continue
                for key, mask in selector.select(min(remaining, MCP_IO_POLL_SEC)):
                    if mask == selectors.EVENT_WRITE:
                        try:
                            pending = pending[os.write(key.fd, pending[:65536]):]
                        except BlockingIOError:
                            continue
                        except BrokenPipeError:
                            pending = pending[len(pending):]
                        if not pending:
                            selector.unregister(key.fileobj)
                            key.fileobj.close()
                    else:
                        buffer = key.data
                        room = _OUTPUT_LIMIT + 1 - len(buffer)
                        chunk = os.read(key.fd, min(room, 65536) if buffer is stdout else 65536)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        if buffer is stderr:
                            stderr_size += len(chunk)
                            stderr_lines += chunk.count(b"\n")
                            stderr_tail.extend(chunk)
                            del stderr_tail[:-_OUTPUT_LIMIT]
                            stderr.extend(chunk[:_OUTPUT_LIMIT - len(stderr)])
                            continue
                        buffer.extend(chunk)
                        if len(buffer) > _OUTPUT_LIMIT:
                            raise _OutputLimitExceeded
        except BaseException:
            _stop_child(child)
            raise

    diagnostic = clip_utf8_edges(bytes(stderr), bytes(stderr_tail), stderr_size, stderr_lines, _OUTPUT_LIMIT)
    try:
        output = stdout.decode("utf-8")
    except UnicodeDecodeError:
        # Never parse a receipt repaired with replacement characters.
        output = ""
    return code, output, diagnostic


def _limit_text(request_id: str | None = None) -> str:
    payload = {"ok": False, "code": "MCP_OUTPUT_LIMIT_EXCEEDED", "evidence_incomplete": True}
    if request_id is not None:
        text = dumps_strict({**payload, "request_id": request_id}, ensure_ascii=False, separators=(",", ":"))
        if len(text.encode("utf-8")) <= _OUTPUT_LIMIT:
            return text
    return dumps_strict(payload)


def _tool_result(text: str, *, failed: bool = False, request_id: str | None = None) -> dict[str, Any]:
    if len(text.encode("utf-8")) > _OUTPUT_LIMIT:
        text, failed = _limit_text(request_id), True
    return {"content": [{"type": "text", "text": text}], "isError": failed}


def _output_result(code: int, stdout: str, request_id: str | None = None) -> dict[str, Any]:
    try:
        decoded = loads_strict(stdout)
    except (ValueError, RecursionError):
        decoded = None
    if not isinstance(decoded, dict):
        payload = {"ok": False, "exit_code": code, "evidence_incomplete": True}
        if code and stdout:
            payload["output"] = clip_utf8(stdout, _PREVIEW_BYTES)
    elif code == 0 or decoded.get("exit_code") == code:
        failed = bool(code) or decoded.get("ok") is False or decoded.get("evidence_incomplete") is True
        return _tool_result(stdout, failed=failed)
    else:
        decoded["exit_code"] = code
        payload = decoded
    text = dumps_strict(payload, ensure_ascii=False, separators=(",", ":"))
    return _tool_result(text, failed=True, request_id=request_id)


def _response(request_id: Any, **body: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, **body}


def _rpc_error(code: int, message: str, request_id: Any = None) -> dict[str, Any]:
    return _response(request_id, error={"code": code, "message": message})


def _rejected(code: str, message: str) -> dict:
    payload = {"ok": False, "code": code, "error": message}
    if event_id := record_rejection(code):
        payload["preflight_event_id"] = event_id
    return _tool_result(dumps_strict(payload), failed=True)


class _Bridge:
    def __init__(self) -> None:
        workspace = Path.cwd()
        # A bridge launched inside a snapshot (or handed over from there) has no host workspace.
        in_releases = _is_installed_runtime(_ROOT) and workspace.is_relative_to(_ROOT.parents[1])
        self._workspace = "" if in_releases else str(workspace)
        self._write_lock = Lock()
        self._slot_lock = Lock()
        self._active: dict[tuple[type, Any], Event] = {}
        self._workers: set[Thread] = set()
        self._versions: dict[Path, str] = {}
        self.stopping = Event()
        self._protocol_version = _PROTOCOL_VERSIONS[0]

    def _send(self, response: dict[str, Any] | list[dict[str, Any]] | None) -> None:
        if response is None:
            return
        line = dumps_strict(response)
        with self._write_lock:
            if self.stopping.is_set():
                return
            try:
                sys.stdout.write(line + "\n")
                sys.stdout.flush()
            except OSError:
                self.stopping.set()

    def _runtime_version(self, target: Path, cancelled: Event, deadline: float) -> str | None:
        with self._slot_lock:
            if target in self._versions:
                return self._versions[target]
        # Each uncached probe follows the cancellation and deadline of its own call.
        version = _read_contract_version(target)
        if version is None:
            _, output, diagnostic = _capture(target, ["status", "--probe"], None, cancelled, deadline)
            if diagnostic:
                print(diagnostic, file=sys.stderr)
            try:
                status = loads_strict(output)
                version = status.get("contract_version") if isinstance(status, dict) else None
            except (ValueError, RecursionError):
                pass
        if not isinstance(version, str) or not version.strip():
            return None
        with self._slot_lock:
            return self._versions.setdefault(target, version)

    def _call(self, params: dict[str, Any], cancelled: Event) -> dict[str, Any]:
        deadline = monotonic() + _TIMEOUT_SECONDS
        try:
            name = params.get("name")
            subcommand = subcommand_from_mcp_tool(name) if isinstance(name, str) else None
            if subcommand is None:
                raise ValueError(f"Unknown BBX tool: {name!r}")
            arguments = params.get("arguments", {})
            if not isinstance(arguments, dict):
                raise ValueError("BBX tool arguments must be an object")
            arguments = bind_mcp_workspace(subcommand, arguments, self._workspace)
            argv, payload = mcp_args_to_cli_argv(subcommand, arguments)
        except ValueError as exc:
            return _rejected("INVALID_ARGUMENTS", str(exc))
        request_id = arguments.get("request_id")
        try:
            target = _runtime_bin()
            version = self._runtime_version(target, cancelled, deadline)
            if version != CLI_CONTRACT_VERSION:
                return _rejected(
                    "MCP_CONTRACT_MISMATCH", f"BBX snapshot contract version changed (bridge {CLI_CONTRACT_VERSION}, "
                    f"runtime {version or 'unknown'}). Reconnect MCP to refresh schemas."
                )
            code, stdout, stderr = _capture(target, argv, payload, cancelled, deadline)
            if stderr:
                print(stderr, file=sys.stderr)
            return _output_result(code, stdout, request_id)
        except _OutputLimitExceeded:
            return _tool_result(_limit_text(request_id), failed=True)
        except Exception as exc:
            return _tool_result(dumps_strict({"ok": False, "error": str(exc)}), failed=True)

    def _run_call(
        self, key: tuple[type, Any], params: dict[str, Any], cancelled: Event,
        respond: Callable[[dict[str, Any] | None], None],
    ) -> None:
        try:
            try:
                result = self._call(params, cancelled)
            finally:
                with self._slot_lock:
                    del self._active[key]
            respond(_response(key[1], result=result))
        finally:
            with self._slot_lock:
                self._workers.remove(current_thread())

    def _receive(
        self, message: Any, respond: Callable[[dict[str, Any] | None], None],
    ) -> None:
        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                or not isinstance(message.get("method"), str)):
            respond(_rpc_error(-32600, "Invalid Request"))
            return
        request_id = message.get("id")
        if request_id is not None and type(request_id) not in (str, int, float):
            respond(_rpc_error(-32600, "Invalid Request"))
            return
        method = message["method"]
        params = message.get("params", {})
        if "id" not in message:
            if method == "notifications/cancelled" and isinstance(params, dict) and "requestId" in params:
                cancelled_id = params["requestId"]
                if cancelled_id is None or type(cancelled_id) in (str, int, float):
                    with self._slot_lock:
                        cancelled = self._active.get((type(cancelled_id), cancelled_id))
                        if cancelled is not None:
                            cancelled.set()
            respond(None)
            return
        if not isinstance(params, dict):
            respond(_rpc_error(-32602, "Expected an object for params", request_id))
        elif method == "initialize":
            requested = params.get("protocolVersion")
            self._protocol_version = requested if requested in _PROTOCOL_VERSIONS else _PROTOCOL_VERSIONS[0]
            respond(_response(request_id, result={
                "protocolVersion": self._protocol_version,
                "serverInfo": {"name": "bbx", "version": CLI_CONTRACT_VERSION},
                "capabilities": {"tools": {}},
            }))
        elif method == "ping":
            respond(_response(request_id, result={}))
        elif method == "tools/list":
            respond(_response(request_id, result={"tools": build_mcp_tool_schemas()}))
        elif method == "tools/call":
            key = (type(request_id), request_id)
            with self._slot_lock:
                if key in self._active:
                    error = "A BBX tool call is already active for this request ID"
                elif len(self._workers) >= _MAX_CALLS:
                    error = "Too many concurrent BBX tool calls"
                else:
                    cancelled = Event()
                    worker = Thread(target=self._run_call, args=(key, params, cancelled, respond), daemon=True)
                    self._active[key] = cancelled
                    self._workers.add(worker)
                    try:
                        worker.start()
                    except RuntimeError as exc:
                        del self._active[key]
                        self._workers.remove(worker)
                        error = str(exc)
                    else:
                        return
            respond(_response(request_id, result=_rejected("MCP_CALL_REJECTED", error)))
        else:
            respond(_rpc_error(-32601, "Method not found", request_id))

    def receive(self, message: Any) -> None:
        if not isinstance(message, list):
            self._receive(message, self._send)
            return
        if not message or self._protocol_version != "2025-03-26":
            self._send(_rpc_error(-32600, "Invalid Request"))
            return

        remaining = len(message)
        responses = [None] * remaining
        lock = Lock()

        def collect(index: int, response: dict[str, Any] | None) -> None:
            nonlocal remaining
            with lock:
                responses[index] = response
                remaining -= 1
                if remaining:
                    return
            batch = [response for response in responses if response is not None]
            if batch:
                self._send(batch)

        for index, item in enumerate(message):
            self._receive(item, partial(collect, index))

    def finish(self) -> None:
        deadline = monotonic() + MCP_SHUTDOWN_GRACE_SEC
        with self._slot_lock:
            for cancelled in self._active.values():
                cancelled.set()
            workers = tuple(self._workers)
        for worker in workers:
            worker.join(timeout=max(0, deadline - monotonic()))


def _try_handover(bridge: _Bridge) -> None:
    # Keep draining stdin while a response worker may be blocked on stdout.
    with bridge._slot_lock:
        if bridge._active or bridge._workers:
            return
    try:
        if not _is_installed_runtime(_ROOT) or resolve_runtime_bin_override():
            return
        with bridge._slot_lock, bridge._write_lock:
            if bridge._active or bridge._workers:
                return
            target = _runtime_bin()
            entry = (target.parent.parent / "assembly" / "bbx_mcp.py").resolve()
            if (not entry.is_file() or entry == Path(__file__).resolve()
                    or _read_contract_version(target) != CLI_CONTRACT_VERSION
                    or not _supports_bridge_handover(entry)):
                return
            sys.stdout.flush()
            sys.stderr.flush()
            os.execv(sys.executable, [
                sys.executable, "-B", "-u", str(entry), f"--protocol-version={bridge._protocol_version}",
            ])
    except (OSError, SyntaxError, ValueError):
        # A release can disappear during cutover. Keep serving on the open pipes.
        return


def _receive_line(bridge: _Bridge, line: bytearray) -> None:
    try:
        message = load_json_strict(line.decode("utf-8"), phase="mcp")
    except BbxError as exc:
        _frame_error(bridge, exc.code, f"Parse error ({exc.code})")
        return
    except UnicodeDecodeError:
        _frame_error(bridge, "INVALID_UTF8", "Parse error")
        return
    bridge.receive(message)


def _frame_error(bridge, code, message):
    response = _rpc_error(-32700, message)
    if event_id := record_rejection(code):
        response["error"]["data"] = {"preflight_event_id": event_id}
    bridge._send(response)


def _serve(bridge):
    pending = bytearray()
    draining = False
    while not bridge.stopping.is_set():
        ready = select.select([0], [], [], MCP_IO_POLL_SEC)[0]
        # Only unread kernel bytes survive execv, even when the pipe is idle.
        if not pending and not draining:
            _try_handover(bridge)
        if not ready:
            continue
        chunk = os.read(0, 4096)
        if not chunk:
            if pending:
                _receive_line(bridge, pending)
            return
        while chunk and not bridge.stopping.is_set():
            part, newline, chunk = chunk.partition(b"\n")
            if not draining:
                if len(pending) + len(part) > _FRAME_LIMIT:
                    pending.clear()
                    draining = True
                    _frame_error(bridge, "MCP_FRAME_TOO_LARGE", "MCP input frame exceeds the byte limit")
                else:
                    pending.extend(part)
                    if newline:
                        _receive_line(bridge, pending)
                        pending.clear()
            if newline:
                draining = False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--protocol-version", choices=_PROTOCOL_VERSIONS, default=_PROTOCOL_VERSIONS[0])
    args = parser.parse_args()
    bridge = _Bridge()
    # An explicit launch inside a snapshot must not pin it against release GC.
    if _ROOT.name == "bbx-runtime" and Path.cwd().is_relative_to(_ROOT.parent):
        anchor_runtime_paths(os.environ)
        os.chdir(_ROOT.parent.parent)
    bridge._protocol_version = args.protocol_version
    try:
        _serve(bridge)
    finally:
        bridge.finish()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
