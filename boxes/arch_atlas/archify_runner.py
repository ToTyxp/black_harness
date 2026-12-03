"""Run and verify the vendored Archify delivery pipeline."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess

_VENDOR_CLI = Path(__file__).resolve().parent / "vendor/archify/bin/archify.mjs"


class ArchifyError(RuntimeError):
    """An Archify command fails to produce a verified artifact."""


def _run(directory: Path, *args: str) -> None:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["ARCHIFY_UPDATE_CHECK_DISABLED"] = "1"
    try:
        with subprocess.Popen(
            ["node", str(_VENDOR_CLI), *args], env=env, cwd=directory, start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", errors="replace",
        ) as process:
            try:
                stdout, stderr = process.communicate(timeout=120)
            except subprocess.TimeoutExpired:
                # Archify also starts Node renderers that write to this build's staging directory.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.communicate()
                raise
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ArchifyError(f"Archify {args[0]}: {error}") from error
    if process.returncode:
        try:
            receipt = json.loads(stdout)
            detail = receipt.get("error") or receipt.get("diagnostic")
            if not detail and receipt.get("diagnostics"):
                detail = receipt["diagnostics"][0].get("message")
        except (ValueError, AttributeError, TypeError, IndexError):
            detail = None
        detail = detail or stderr.strip() or stdout.strip()
        raise ArchifyError(f"Archify {args[0]} exited with {process.returncode}: {detail[:1800]}")


def render_atlas(
    ir_path: Path, html_path: Path, delta_path: Path, *, repo_root: Path,
    has_repository: bool, prev_ir_path: Path | None,
) -> tuple[str, ...]:
    directory = ir_path.parent
    quality = ("--json", "--quality", "standard")
    root = ("--repo-root", str(repo_root))
    evidence = root if has_repository else ()
    _run(directory, "validate", "architecture", str(ir_path), *quality, *evidence)
    _run(directory, "deliver", "architecture", str(ir_path), str(html_path), "--no-update-notice", *quality, *evidence)
    _run(directory, "check", str(html_path), "--require-provenance", "--json")
    if prev_ir_path is None:
        return ()
    try:
        previous = json.loads(prev_ir_path.read_text(encoding="utf-8"))
        prev_repository = bool(previous["meta"].get("repository"))
        _run(directory, "validate", "architecture", str(prev_ir_path), *quality, *(root if prev_repository else ()))
        compare_evidence = root if has_repository and prev_repository else ()
        _run(directory, "compare", "architecture", str(prev_ir_path), str(ir_path), str(delta_path), *quality, *compare_evidence)
    except (OSError, ValueError, KeyError, AttributeError, TypeError, ArchifyError) as error:
        delta_path.unlink(missing_ok=True)
        return (f"Atlas comparison is unavailable: {error}",)
    return ()
