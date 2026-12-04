"""Run the unified steward judge against a read-only commit snapshot."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from .store import PatrolStoreError

HERE = Path(__file__).resolve().parent
PROMPTS_DIR = HERE / "prompts"


def resolve_runtime_bbx_bin() -> Path:
    env_bin = os.environ.get("BBX_RUNTIME_BIN", "").strip()
    if env_bin:
        return Path(env_bin).expanduser()
    # Prefer sibling bundle in immutable release snapshot: <releases>/<sha>/bbx-steward/boxes/posthoc_steward
    release_candidate = HERE.parents[2] / "bbx-runtime" / "bin" / "bbx"
    if release_candidate.is_file():
        return release_candidate
    current_candidate = Path("~/.gemini-codex-runs/releases/current/bbx-runtime/bin/bbx").expanduser()
    if current_candidate.is_file():
        return current_candidate
    plugin_candidate = Path("~/.gemini/config/plugins/bbx-runtime/bin/bbx").expanduser()
    if plugin_candidate.is_file():
        return plugin_candidate
    repo_fallback = HERE.parents[1] / "assembly" / "bbx_cli.py"
    return repo_fallback


def _invoke_runtime_bbx(bbx_bin: Path, *args: str, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    first_line = b""
    try:
        with bbx_bin.open("rb") as stream:
            first_line = stream.readline(128)
    except OSError:
        pass
    if bbx_bin.suffix == ".py" or b"python" in first_line:
        cmd = [sys.executable, "-B", str(bbx_bin), *args]
    else:
        cmd = [str(bbx_bin), *args]
    return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)


def check_codex_runtime_ready(bbx_bin: Path | None = None) -> tuple[bool, str]:
    """Use bbx status --probe to check Codex and proxy readiness without writing to FactLedger."""
    target = bbx_bin or resolve_runtime_bbx_bin()
    if not target.is_file():
        return False, f"bbx runtime binary not found: {target}"
    try:
        proc = _invoke_runtime_bbx(target, "status", "--probe", timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    if proc.returncode != 0:
        try:
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
            return False, str(payload.get("errors") or payload.get("error") or "bbx status --probe failed")
        except Exception:
            return False, (proc.stderr or proc.stdout or "bbx status --probe failed").strip()
    return True, ""


def judge_event(
    bbx_bin: Path,
    target_cwd: Path,
    scratch: Path,
    request_payload: dict[str, Any],
) -> dict[str, Any]:
    prompt_file = scratch / "judge.json"
    output_file = scratch / "judge-result.json"
    prompt_file.write_text(json.dumps(request_payload, ensure_ascii=False), encoding="utf-8")
    proc = _invoke_runtime_bbx(
        bbx_bin,
        "exec",
        str(target_cwd),
        "--sandbox",
        "readonly",
        "--instructions",
        str(PROMPTS_DIR / "STEWARD_JUDGE_PROMPT.md"),
        "--prompt",
        str(prompt_file),
        "--out",
        str(output_file),
        timeout=600,
    )
    if proc.returncode != 0 and "timeout" in (proc.stderr + proc.stdout).casefold():
        raise subprocess.TimeoutExpired("steward judge", 600)
    if proc.returncode != 0 or not output_file.is_file():
        raise PatrolStoreError(f"Steward judge exec failed (rc={proc.returncode})")
    raw_text = output_file.read_text(encoding="utf-8").strip()
    if raw_text.startswith("```"):
        lines = raw_text.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == "```":
            raw_text = "\n".join(lines[1:-1]).strip()
    try:
        result = json.loads(raw_text)
    except (ValueError, RecursionError) as exc:
        raise PatrolStoreError("Steward judge returned invalid JSON") from exc
    if not isinstance(result, dict):
        raise PatrolStoreError("Steward judge must return a JSON object")
    return result
