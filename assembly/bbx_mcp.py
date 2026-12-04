#!/usr/bin/env python3
"""Serve the shared BBX tool contract over newline-delimited Stdio JSON-RPC."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import selectors
import subprocess
import sys
from threading import Event, Lock, Thread
from time import monotonic
from typing import Any

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from contracts.cli_contract import (
    CLI_CONTRACT_VERSION, build_mcp_tool_schemas, mcp_args_to_cli_argv, subcommand_from_mcp_tool,
)

_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_TIMEOUT_SECONDS = 930
_OUTPUT_LIMIT = 1_048_576


def _runtime_bin() -> Path:
    if override := os.environ.get("BBX_RUNTIME_BIN"):
        candidate = Path(override).expanduser()
    else:
        root = Path(__file__).resolve().parents[1]
        releases = root.parent.parent
        installed = root.name == "bbx-runtime" and (
            releases.name == "releases"
            or re.fullmatch(r"[0-9a-f]{40}", root.parent.name)
            or (releases / "current").is_symlink()
        )
        if installed:
            candidate = releases / "current" / "bbx-runtime" / "bin" / "bbx"
        else:
            current = Path.home() / ".gemini-codex-runs" / "releases" / "current" / "bbx-runtime" / "bin" / "bbx"
            candidate = current if current.is_file() else root / "bin" / "bbx"
    target = candidate.resolve(strict=True)
    if not target.is_file():
        raise ValueError(f"BBX runtime entry is not a file: {target}")
    return target


def _read_contract_version(target: Path) -> str | None:
    contract = target.parent.parent / "contracts" / "cli_contract.py"
    if not contract.is_file():
        return None
    for node in ast.parse(contract.read_bytes()).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(name, ast.Name) and name.id == "CLI_CONTRACT_VERSION" for name in node.targets
        ) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            return node.value.value
    return None


def _stop_child(child: subprocess.Popen) -> None:
    if child.poll() is not None:
        return
    try:
        child.terminate()
        child.wait(timeout=2)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()
    except ProcessLookupError:
        child.wait()


def _capture(
    target: Path, argv: list[str], payload: str | None, cancelled: Event, deadline: float,
) -> tuple[int, str, str]:
    command = [str(target)] if os.access(target, os.X_OK) else [sys.executable, "-B", str(target)]
    pending = memoryview(payload.encode("utf-8") if payload is not None else b"")
    stdout, stderr = bytearray(), bytearray()
    with subprocess.Popen(
        [*command, *argv],
        stdin=subprocess.PIPE if payload is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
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
                    cancelled.wait(min(remaining, 0.1))
                    continue
                for key, mask in selector.select(min(remaining, 0.1)):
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
                        chunk = os.read(key.fd, 65536)
                        if chunk:
                            key.data.extend(chunk[:max(0, _OUTPUT_LIMIT + 1 - len(key.data))])
                        else:
                            selector.unregister(key.fileobj)
        finally:
            _stop_child(child)

    def decode(buffer: bytearray, stream: str) -> str:
        result = buffer[:_OUTPUT_LIMIT].decode("utf-8", errors="replace")
        if len(buffer) > _OUTPUT_LIMIT:
            result += f"\n[BBX {stream} truncated at {_OUTPUT_LIMIT} bytes]"
        return result

    return code, decode(stdout, "stdout"), decode(stderr, "stderr")


def _tool_result(text: str, *, failed: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": failed}


def _output_result(code: int, stdout: str) -> dict[str, Any]:
    if code == 0:
        return _tool_result(stdout)
    try:
        decoded = json.loads(stdout)
    except (ValueError, RecursionError):
        decoded = None
    if isinstance(decoded, dict):
        if decoded.get("exit_code") == code:
            return _tool_result(stdout, failed=True)
        decoded["exit_code"] = code
        payload = decoded
    else:
        payload = {"ok": False, "exit_code": code, "output": stdout}
    return _tool_result(json.dumps(payload, ensure_ascii=False), failed=True)


class _Bridge:
    def __init__(self) -> None:
        self._write_lock = Lock()
        self._slot_lock = Lock()
        self._active: tuple[Any, Event, Thread] | None = None
        self._versions: dict[Path, str | None] = {}

    def _send(self, request_id: Any, **response: Any) -> None:
        line = json.dumps({"jsonrpc": "2.0", "id": request_id, **response})
        with self._write_lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    def _call(self, request_id: Any, params: dict[str, Any], cancelled: Event) -> None:
        deadline = monotonic() + _TIMEOUT_SECONDS
        try:
            name = params.get("name")
            subcommand = subcommand_from_mcp_tool(name) if isinstance(name, str) else None
            if subcommand is None:
                raise ValueError(f"Unknown BBX tool: {name!r}")
            arguments = params.get("arguments", {})
            if not isinstance(arguments, dict):
                raise ValueError("BBX tool arguments must be an object")
            argv, payload = mcp_args_to_cli_argv(subcommand, arguments)
            target = _runtime_bin()
            if target not in self._versions:
                version = _read_contract_version(target)
                if version is None:
                    _, output, diagnostic = _capture(target, ["status", "--probe"], None, cancelled, deadline)
                    if diagnostic:
                        print(diagnostic, file=sys.stderr)
                    try:
                        status = json.loads(output)
                        version = status.get("contract_version") if isinstance(status, dict) else None
                    except (ValueError, RecursionError):
                        pass
                self._versions[target] = version
            version = self._versions[target]
            if version != CLI_CONTRACT_VERSION:
                raise ValueError(
                    f"BBX snapshot contract version changed (bridge {CLI_CONTRACT_VERSION}, "
                    f"runtime {version or 'unknown'}). Reconnect MCP to refresh schemas."
                )
            if cancelled.is_set():
                raise ValueError("BBX tool call cancelled")
            code, stdout, stderr = _capture(target, argv, payload, cancelled, deadline)
            if stderr:
                print(stderr, file=sys.stderr)
            result = _output_result(code, stdout)
        except Exception as exc:
            result = _tool_result(json.dumps({"ok": False, "error": str(exc)}), failed=True)
        with self._slot_lock:
            self._active = None
            self._send(request_id, result=result)

    def receive(self, message: dict[str, Any]) -> None:
        request_id = message.get("id")
        method = message.get("method")
        params = message.get("params", {})
        if method == "notifications/cancelled":
            with self._slot_lock:
                if self._active and isinstance(params, dict) and "requestId" in params:
                    active_id, cancelled, _ = self._active
                    if type(params["requestId"]) is type(active_id) and params["requestId"] == active_id:
                        cancelled.set()
            return
        if "id" not in message:
            return
        if not isinstance(params, dict):
            self._send(request_id, error={"code": -32602, "message": "Expected an object for params"})
        elif method == "initialize":
            requested = params.get("protocolVersion")
            self._send(request_id, result={
                "protocolVersion": requested if requested in _PROTOCOL_VERSIONS else _PROTOCOL_VERSIONS[0],
                "serverInfo": {"name": "bbx", "version": CLI_CONTRACT_VERSION},
                "capabilities": {"tools": {}},
            })
        elif method == "ping":
            self._send(request_id, result={})
        elif method == "tools/list":
            self._send(request_id, result={"tools": build_mcp_tool_schemas()})
        elif method == "tools/call":
            with self._slot_lock:
                if self._active:
                    self._send(request_id, result=_tool_result("A BBX tool call is already active", failed=True))
                    return
                cancelled = Event()
                worker = Thread(target=self._call, args=(request_id, params, cancelled))
                self._active = (request_id, cancelled, worker)
                worker.start()
        else:
            self._send(request_id, error={"code": -32601, "message": "Method not found"})

    def finish(self) -> None:
        with self._slot_lock:
            active = self._active
        if active:
            active[2].join()


def main() -> int:
    bridge = _Bridge()
    for line in sys.stdin.buffer:
        try:
            message = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError):
            bridge._send(None, error={"code": -32700, "message": "Parse error"})
            continue
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
            bridge._send(None, error={"code": -32600, "message": "Invalid Request"})
            continue
        bridge.receive(message)
    bridge.finish()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
