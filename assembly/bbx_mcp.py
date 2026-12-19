#!/usr/bin/env python3
"""Serve the shared BBX tool contract over newline-delimited Stdio JSON-RPC."""

from __future__ import annotations

import ast
from contextlib import ExitStack
from functools import partial
from mmap import ACCESS_READ, mmap
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import sys
from tempfile import TemporaryFile
from threading import Event, Lock, Thread, current_thread
from time import monotonic, sleep
from typing import Any, Callable, Iterator

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from contracts.cli.cli_contract import (
    CLI_CONTRACT_VERSION,
    MCP_CALL_TIMEOUT_SEC as _TIMEOUT_SECONDS,
    MCP_CHILD_TERM_GRACE_SEC,
    MCP_IO_POLL_SEC,
    MCP_METADATA_VALUE_BYTES as _METADATA_VALUE_BYTES,
    MCP_OUTPUT_LIMIT_BYTES as _OUTPUT_LIMIT,
    MCP_PREVIEW_BYTES as _PREVIEW_BYTES,
    MCP_SHUTDOWN_GRACE_SEC,
    RUNS_HOME_SUBDIR,
    build_mcp_tool_schemas,
    mcp_args_to_cli_argv,
    subcommand_from_mcp_tool,
)
from contracts.primitives.json_strict import dumps_strict, load_json_strict, loads_strict, scan_object_fields
from vocab import BbxError

_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_RESULT_METADATA = frozenset({
    "ok", "exit_code", "preflight_event_id", "run_id", "child_wt", "head_sha", "branch",
    "reason", "code", "error", "summary", "request_id", "lease_id", "ticket", "tickets",
    "instance_id", "contract_version", "verdict", "intent_aligned", "verified_sha",
    "reviewed_sha", "state", "landed_oid", "round", "out", "out_path",
})
_COMMAND_METADATA = {
    "delegate": {"ok", "delegation_id", "generation", "state", "child_branch", "lock_header",
                 "frozen_draft_sha", "merged_oid", "takeover_oid"},
    "review": {"review_mode", "repo_head_sha", "head_drifted"},
    "exec": {"repo_head_sha", "head_drifted"},
    "submit": {"lease_index_warning", "job_host_diag_warning", "replayed"},
    "merge-main": {"main_after"},
    "merge-branch": {"main_after"},
}
_TICKET_IDENTITY = ("lease_id", "run_id", "slice_id", "state", "generation")
_JSON_TOKEN = re.compile(rb'[{\[}\],:"]')
_JSON_STRING_TOKEN = re.compile(rb'\\.|"', re.DOTALL)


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
            current = Path.home() / RUNS_HOME_SUBDIR / "releases" / "current" / "bbx-runtime" / "bin" / "bbx"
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


def _json_delimiters(data: mmap, start: int, end: int) -> Iterator[tuple[bytes, int]]:
    """Scan structural JSON punctuation without loading the strings between it."""
    position = start
    while match := _JSON_TOKEN.search(data, position, end):
        position = match.end()
        if match[0] != b'"':
            yield match[0], match.start()
            continue
        for token in _JSON_STRING_TOKEN.finditer(data, position, end):
            if token[0] == b'"':
                position = token.end()
                break
        else:
            return


def _members(data: mmap, start: int, end: int) -> Iterator[tuple[str | None, int, int]]:
    """Yield direct object fields or array elements as byte ranges."""
    depth = 0
    key = None
    for token, offset in _json_delimiters(data, start, end):
        if depth == 0:
            if token not in (b"{", b"["):
                break
            field_start = value_start = offset + 1
        elif depth == 1:
            if token == b":":
                if offset - field_start <= _METADATA_VALUE_BYTES:
                    key = loads_strict(data[field_start:offset])
                value_start = offset + 1
            elif token in (b",", b"}", b"]"):
                if (key is not None or offset - value_start > _METADATA_VALUE_BYTES
                        or data[value_start:offset].strip()):
                    yield key, value_start, offset
                field_start = value_start = offset + 1
                key = None
        if token in (b"{", b"["):
            depth += 1
        elif token in (b"}", b"]"):
            depth -= 1
            if depth == 0:
                return
    raise ValueError("Incomplete JSON container")


def _compact_tickets(data: mmap, start: int, end: int) -> list[dict[str, Any]]:
    tickets = []
    remaining = _OUTPUT_LIMIT
    for _, left, right in _members(data, start, end):
        identity = {}
        for key, first, last in _members(data, left, right):
            if key in _TICKET_IDENTITY and last - first <= _METADATA_VALUE_BYTES:
                identity[key] = loads_strict(data[first:last])
        if len(identity) != len(_TICKET_IDENTITY):
            raise ValueError("Incomplete ticket identity")
        remaining -= len(dumps_strict(identity, separators=(",", ":"))) + 1
        if remaining < 0:
            raise ValueError("Ticket identities exceed the output limit")
        tickets.append(identity)
    return tickets


def _bounded_json(data: mmap, code: int, command: str, request_id: str | None) -> tuple[str, bool]:
    """Keep command evidence ahead of diagnostics when the receipt is oversized."""
    result: dict[str, Any] = {"ok": code == 0, "exit_code": code, "truncated": True}
    failure = {**result, "ok": False, "evidence_incomplete": True}

    def encode(payload: dict[str, Any]) -> str:
        return dumps_strict(payload, separators=(",", ":"))

    def keep_request_id(value: Any) -> bool:
        # Reserve the complete replay key even if only the failure receipt fits.
        if not isinstance(value, str) or not value.strip():
            return False
        if len(encode({**failure, "request_id": value})) > _OUTPUT_LIMIT:
            return False
        result["request_id"] = failure["request_id"] = value
        return True

    fields = _RESULT_METADATA.union(_COMMAND_METADATA.get(command, ()))
    incomplete = request_id is not None and not keep_request_id(request_id)
    try:
        for field, (start, end) in scan_object_fields(data, fields).items():
            try:
                if field == "request_id":
                    if end - start > _OUTPUT_LIMIT or not keep_request_id(loads_strict(data[start:end])):
                        incomplete = True
                elif end - start <= _METADATA_VALUE_BYTES:
                    value = loads_strict(data[start:end])
                    if field not in ("ok", "exit_code") or type(value) is type(result[field]):
                        result[field] = value
                elif field == "tickets":
                    result[field] = _compact_tickets(data, start, end)
                elif field in {"reason", "code", "error", "summary"}:
                    fragment = data[start:start + _METADATA_VALUE_BYTES]
                    result[field] = fragment.decode("utf-8", errors="ignore").lstrip().removeprefix('"')
                else:
                    incomplete = True
            except (ValueError, RecursionError):
                # Keep scanning for request_id even after a ticket overflow.
                incomplete = True
    except (OSError, ValueError, RecursionError):
        incomplete = True

    incomplete = incomplete or result.get("verdict") == "ISSUES_FOUND"
    if incomplete:
        result.update(ok=False, evidence_incomplete=True)
    result["raw_preview"] = data[:_PREVIEW_BYTES].decode("utf-8", errors="replace")
    output = encode(result)
    if len(output) <= _OUTPUT_LIMIT:
        return output, incomplete
    for key in ("raw_preview", "summary", "reason", "error", "code"):
        result.pop(key, None)
    output = encode(result)
    if len(output) <= _OUTPUT_LIMIT:
        return output, incomplete
    result.pop("tickets", None)
    result.update(ok=False, evidence_incomplete=True)
    output = encode(result)
    return (output if len(output) <= _OUTPUT_LIMIT else encode(failure)), True


def _capture(
    target: Path, argv: list[str], payload: str | None, cancelled: Event, deadline: float,
    *, request_id: str | None = None,
) -> tuple[int, str, str, bool]:
    if cancelled.is_set():
        raise ValueError("BBX tool call cancelled")
    command = [str(target)]
    if target.suffix == ".py" or not os.access(target, os.X_OK):
        command = [sys.executable, "-B", str(target)]
    pending = memoryview(payload.encode("utf-8") if payload is not None else b"")
    stdout, stderr = bytearray(), bytearray()
    with subprocess.Popen(
        [*command, *argv],
        stdin=subprocess.PIPE if payload is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        start_new_session=True,
    ) as child, selectors.DefaultSelector() as selector, ExitStack() as capture_files:
        json_output = None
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
                        chunk = os.read(key.fd, 65536)
                        if chunk:
                            buffer = key.data
                            if buffer is stdout and json_output is not None:
                                json_output.write(chunk)
                            elif len(buffer) <= _OUTPUT_LIMIT:
                                limit = _OUTPUT_LIMIT + 1 - len(buffer)
                                buffer.extend(chunk[:limit])
                                if buffer is stdout and len(buffer) > _OUTPUT_LIMIT:
                                    json_output = capture_files.enter_context(TemporaryFile())
                                    json_output.write(buffer)
                                    json_output.write(chunk[limit:])
                        else:
                            selector.unregister(key.fileobj)
        except BaseException:
            _stop_child(child)
            raise

        if json_output is not None:
            json_output.flush()
            with mmap(json_output.fileno(), 0, access=ACCESS_READ) as data:
                bounded_stdout, incomplete = _bounded_json(data, code, argv[0], request_id)
                # Preserve bounded plain-text diagnostics from failed commands.
                if code and incomplete and not stdout.lstrip().startswith((b"{", b"[")):
                    bounded_stdout = None
        else:
            bounded_stdout, incomplete = None, False

    def decode(buffer: bytearray, stream: str) -> str:
        result = buffer[:_OUTPUT_LIMIT].decode("utf-8", errors="replace")
        if len(buffer) > _OUTPUT_LIMIT:
            result += f"\n[BBX {stream} truncated at {_OUTPUT_LIMIT} bytes]"
        return result

    if bounded_stdout is not None:
        output = bounded_stdout
    elif len(stdout) > _OUTPUT_LIMIT:
        output = decode(stdout, "stdout")
    else:
        try:
            output = stdout.decode("utf-8")
        except UnicodeDecodeError:
            # Never parse a receipt repaired with replacement characters.
            output, incomplete = "", True
    return code, output, decode(stderr, "stderr"), incomplete


def _tool_result(text: str, *, failed: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": failed}


def _output_result(code: int, stdout: str, incomplete: bool) -> dict[str, Any]:
    try:
        decoded = loads_strict(stdout)
    except (ValueError, RecursionError):
        decoded = None
    if not isinstance(decoded, dict):
        payload = {"ok": False, "exit_code": code, "evidence_incomplete": True}
        if code and stdout:
            payload["output"] = stdout
    elif code == 0 or decoded.get("exit_code") == code:
        return _tool_result(stdout, failed=bool(code) or incomplete)
    else:
        decoded["exit_code"] = code
        payload = decoded
    return _tool_result(dumps_strict(payload, ensure_ascii=False), failed=True)


def _response(request_id: Any, **body: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, **body}


def _rpc_error(code: int, message: str, request_id: Any = None) -> dict[str, Any]:
    return _response(request_id, error={"code": code, "message": message})


class _Bridge:
    def __init__(self) -> None:
        self._write_lock = Lock()
        self._slot_lock = Lock()
        self._active: dict[tuple[type, Any], Event] = {}
        self._workers: set[Thread] = set()
        self._versions: dict[Path, str | None] = {}
        self._protocol_version = _PROTOCOL_VERSIONS[0]

    def _send(self, response: dict[str, Any] | list[dict[str, Any]] | None) -> None:
        if response is None:
            return
        line = dumps_strict(response)
        with self._write_lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    def _runtime_version(self, target: Path, cancelled: Event, deadline: float) -> str | None:
        with self._slot_lock:
            if target in self._versions:
                return self._versions[target]
        # Each uncached probe follows the cancellation and deadline of its own call.
        version = _read_contract_version(target)
        if version is None:
            _, output, diagnostic, _ = _capture(target, ["status", "--probe"], None, cancelled, deadline)
            if diagnostic:
                print(diagnostic, file=sys.stderr)
            try:
                status = loads_strict(output)
                version = status.get("contract_version") if isinstance(status, dict) else None
            except (ValueError, RecursionError):
                pass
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
            argv, payload = mcp_args_to_cli_argv(subcommand, arguments)
        except ValueError as exc:
            from assembly.container import record_rejection

            record_rejection("INVALID_ARGUMENTS")
            return _tool_result(dumps_strict({"ok": False, "error": str(exc)}), failed=True)
        try:
            target = _runtime_bin()
            version = self._runtime_version(target, cancelled, deadline)
            if version != CLI_CONTRACT_VERSION:
                raise ValueError(
                    f"BBX snapshot contract version changed (bridge {CLI_CONTRACT_VERSION}, "
                    f"runtime {version or 'unknown'}). Reconnect MCP to refresh schemas."
                )
            code, stdout, stderr, incomplete = _capture(
                target, argv, payload, cancelled, deadline, request_id=arguments.get("request_id"),
            )
            if stderr:
                print(stderr, file=sys.stderr)
            return _output_result(code, stdout, incomplete)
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
            respond(_response(request_id, result=_tool_result(error, failed=True)))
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


def main() -> int:
    bridge = _Bridge()
    for line in sys.stdin.buffer:
        try:
            message = load_json_strict(line.decode("utf-8"), phase="mcp")
        except BbxError as exc:
            from assembly.container import record_rejection

            record_rejection(exc.code)
            bridge._send(_rpc_error(-32700, f"Parse error ({exc.code})"))
            continue
        except UnicodeDecodeError:
            bridge._send(_rpc_error(-32700, "Parse error"))
            continue
        bridge.receive(message)
    bridge.finish()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
