"""Render the LaunchAgent that runs the standalone triage scanner."""

import os
from pathlib import Path
import plistlib
import sys

LAUNCHD_LABEL = "com.gemini-codex.triage-mailer"


def render_launchd_plist(
    alerter_path: str | os.PathLike[str],
    interval_sec: int = 7200,
    *,
    state_dir: str | os.PathLike[str] | None = None,
    input_path: str | os.PathLike[str] | None = None,
    log_dir: str | os.PathLike[str] | None = None,
) -> bytes:
    """Return XML plist bytes for periodic triage execution."""
    if type(interval_sec) is not int or interval_sec <= 0:
        raise ValueError("LaunchAgent interval must be a positive integer")
    if input_path is not None and log_dir is not None:
        raise ValueError("Specify at most one of input_path or log_dir")
    script = str(Path(alerter_path).expanduser().absolute())
    args = [sys.executable or "/usr/bin/python3", "-B", script, "--run-once"]
    for flag, path in (("--state-dir", state_dir), ("--input", input_path), ("--log-dir", log_dir)):
        if path is not None:
            args.extend([flag, str(Path(path).expanduser().absolute())])
    return plistlib.dumps({
        "Label": LAUNCHD_LABEL, "ProgramArguments": args, "StartInterval": interval_sec, "RunAtLoad": True,
    })
