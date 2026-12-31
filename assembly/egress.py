"""Standard streams and user-requested output files for the assembled runtime."""

from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
from stat import S_ISREG
import sys
from typing import Any
from uuid import uuid4

from contracts.cli.receipt_contract import OutputProfile, encode_cli_receipt
from contracts.primitives.json_strict import dumps_strict
from vocab import BbxError

EGRESS_PORTS = (
    "emit_cli_receipt", "emit_mcp_frame", "emit_hook_json", "write_output_file", "emit_diag_stderr",
)


def emit_cli_receipt(payload: Mapping[str, Any], profile: OutputProfile, *, command: str,
                     exit_code: int = 0) -> bool:
    if exit_code and (type(payload.get("exit_code")) is not int or payload["exit_code"] != exit_code):
        payload = {**payload, "exit_code": exit_code}
    frame = encode_cli_receipt(payload, profile, command=command)
    try:
        sys.stdout.write(frame.decode("utf-8"))
        sys.stdout.flush()
    except BrokenPipeError:
        # Redirect the descriptor so interpreter shutdown can flush the original stream.
        try:
            stdout_fd = sys.stdout.fileno()
            if type(stdout_fd) is not int or stdout_fd < 0:
                raise ValueError("Invalid stdout descriptor")
        except (AttributeError, OSError, TypeError, ValueError):
            sys.stdout = open(os.devnull, "w", encoding="utf-8")
        else:
            with open(os.devnull, "w", encoding="utf-8") as sink:
                os.dup2(sink.fileno(), stdout_fd)
        return False
    return True


def encode_mcp_error(payload: Mapping[str, Any]) -> str:
    """Return the bounded inner frame as MCP text without writing a response."""
    return encode_cli_receipt(payload, profile="mcp", command="error").decode("utf-8")


def emit_mcp_frame(response: dict[str, Any] | list[dict[str, Any]]) -> None:
    """The bridge holds its write lock across the complete JSON-RPC frame."""
    sys.stdout.write(dumps_strict(response) + "\n")
    sys.stdout.flush()


def emit_hook_json(payload: Mapping[str, Any] | str, *, ensure_ascii: bool = False) -> None:
    """Accept a hook object or an already encoded hook line."""
    line = payload if isinstance(payload, str) else dumps_strict(dict(payload), ensure_ascii=ensure_ascii)
    sys.stdout.write(line.removesuffix("\n") + "\n")
    sys.stdout.flush()


def write_output_file(path: Path, content: str, *, phase: str = "exec") -> None:
    """Check and replace the original leaf relative to the same open directory."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                current = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                current = None
            if current is not None and not S_ISREG(current.st_mode):
                raise OSError("Output path must be a regular file")
            temp_name = f".bbx-out-{uuid4().hex}"
            temp_fd = os.open(
                temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent_fd,
            )
            try:
                with os.fdopen(temp_fd, "w", encoding="utf-8") as stream:
                    stream.write(content)
                os.replace(temp_name, path.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            except BaseException:
                os.unlink(temp_name, dir_fd=parent_fd)
                raise
        finally:
            os.close(parent_fd)
    except (OSError, ValueError) as exc:
        raise BbxError(phase, "OUTPUT_WRITE_FAILED", f"{path}: {exc}") from exc


def emit_diag_stderr(diag: Mapping[str, Any] | str, *, flush: bool = False) -> None:
    line = diag if isinstance(diag, str) else dumps_strict(dict(diag))
    sys.stderr.write(line.removesuffix("\n") + "\n")
    if flush:
        sys.stderr.flush()


def flush_stdio() -> None:
    sys.stdout.flush()
    sys.stderr.flush()
