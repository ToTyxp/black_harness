"""Host session identity and shared guard policy."""

import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
from typing import Optional, Tuple

from .bbx_cli_spec import validate_patrol_options
from .defaults import (
    DEFAULT_WORKSPACE_AUTOPILOT, DEFAULT_WORKSPACE_PAUSED, resolve_entry_autopilot, resolve_entry_paused,
)

CREDENTIAL_ROOTS = ("~/.ssh", "~/.aws")
GH_CREDENTIAL_ROOTS = ("~/.config/gh",)
PATROL_STRIP_ENV_VARS = ("GH_TOKEN", "GITHUB_TOKEN")
CREDENTIAL_BASENAMES = frozenset({"auth.json"})
CODEX_SENSITIVE_PATHS = ("~/.codex/.env", "~/.codex/config.toml", "~/.codex/proxy-switcher-backups")
WORKER_SANDBOX_EXTRA_DENY = ("~/.gemini/antigravity", "~/.codex")
BBX_CONFIG_ROOT = "~/.config/codex-blackbox"
BBX_RUNS_ROOT = "~/.gemini-codex-runs"
BBX_LOG_ROOT = BBX_RUNS_ROOT + "/logs"
WORKER_DENIED_PATH_PARTS = CREDENTIAL_BASENAMES | frozenset({".git", ".codex", ".aws", ".ssh", "codex-blackbox"})
HOST_COMMANDS = frozenset({"sudo", "launchctl", "security", "osascript"})
WORKER_DENIED_PROGRAMS = HOST_COMMANDS | frozenset({"bbx_ctl.py", "bbx_codex_pool.py"})
PATROL_DENIED_PROGRAMS = WORKER_DENIED_PROGRAMS | {"gh"}
COORDINATOR_ONLY_SINGLE = frozenset({"publish-plugin-release.sh"})
COORDINATOR_ONLY_SUBCMDS = {
    ("resolve_ticket.py", "resolve"), ("bbx.py", "merge-main"), ("bbx.py", "land-batch"), ("bbx.py", "autopilot"),
}
BBX_AUTO_ALLOW_SUBCMDS = frozenset({
    "child-create", "run", "stage", "recast", "land-batch", "review", "atlas", "autopilot", "probe", "status", "gc",
})
BBX_ASK_SUBCMDS = frozenset({"batch-init", "update-spec", "merge-main"})
BBX_READ_ONLY_SUBCMDS = frozenset({"status", "probe", "gc", "atlas"})
BBX_INSTALLED_PLUGIN = "~/.gemini/config/plugins/codex-blackbox"
MOTHER_REPO_MARKER = os.path.join("scripts", "publish-plugin-release.sh")
REVIEW_SANDBOX_PREFIX = "bbx-review-"


def patrol_command_access(subcommand, action, flags):
    """Return the access policy for a parsed patrol command."""
    if subcommand != "patrol" or flags is None:
        return None
    try:
        validate_patrol_options(action, flags)
    except ValueError:
        return None
    if action == "publish":
        return "confirmation"
    if action in {"list", "show"} or (action == "schedule" and "--status" in flags):
        return "read"
    return "coordinator"


def review_sandbox_cwd(cwd):
    path = Path(cwd)
    return (path.name == "work" and path.parent.name.startswith(REVIEW_SANDBOX_PREFIX)
            and path.parent.parent == Path(tempfile.gettempdir()).resolve() and path.resolve() == path)


def home_path(path, home):
    path = os.fspath(path)
    if path == "~":
        return os.fspath(home)
    if path.startswith("~/"):
        return os.fspath(home).rstrip(os.sep) + path[1:]
    return os.path.expanduser(path)


def bbx_internal_roots(config_dir=None, *, home=None):
    home = Path.home() if home is None else home
    if config_dir is None:
        override = os.environ.get("CODEX_BLACKBOX_CONFIG_DIR", "").strip()
        config_roots = tuple(home_path(path, home) for path in (BBX_CONFIG_ROOT, override) if path)
    else:
        config_roots = (str(config_dir),)
    roots = (*config_roots, home_path(BBX_LOG_ROOT, home))
    if log_dir := os.environ.get("CODEX_BLACKBOX_LOG_DIR", "").strip():
        roots += (os.path.realpath(home_path(log_dir, home)),)
    return roots


def worker_seatbelt_denied_paths(config_dir=None, *, home=None):
    return {*CREDENTIAL_ROOTS, *WORKER_SANDBOX_EXTRA_DENY, *bbx_internal_roots(config_dir, home=home)}


def patrol_credential_roots(*, home=None):
    home = Path.home() if home is None else home
    roots = {Path(home_path(path, home)) for path in GH_CREDENTIAL_ROOTS}
    for key, suffix in (("GH_CONFIG_DIR", ""), ("XDG_CONFIG_HOME", "gh")):
        if (config := os.environ.get(key)) and (root := Path(home_path(config, home))).is_absolute():
            roots.add(root / suffix)
    return roots


def patrol_program_paths():
    """Resolve the host installations of programs excluded from patrol tools."""
    return {Path(executable) for directory in os.get_exec_path() if os.path.isabs(directory)
            for name in PATROL_DENIED_PROGRAMS if (executable := shutil.which(name, path=directory))}


def patrol_permission_profile(config_dir, cwd, repo, readonly):
    home = Path.home()
    blocked = {Path(home_path(path, home)) for path in worker_seatbelt_denied_paths(config_dir, home=home)}
    blocked.update(patrol_credential_roots(home=home), patrol_program_paths())
    if repo and Path(repo).resolve() != Path(cwd):
        blocked.update((Path(repo).resolve(), Path(workspace_root(os.fspath(repo)))))
    filesystem = {":root": "read"}
    if not readonly:
        filesystem[str(cwd)] = "write"
    filesystem.update({str(path): "none" for path in sorted(blocked | {path.resolve() for path in blocked})})
    return {"filesystem": filesystem, "network": {"enabled": False}}


def trusted_bbx_scripts(home=None):
    home = Path.home() if home is None else home
    plugin = Path(__file__).resolve().parents[1]
    installed = Path(home_path(BBX_INSTALLED_PLUGIN, home)).resolve()
    return {root / "runtime" / "bbx.py" for root in (plugin, installed)}


def host_protected_roots(non_root):
    if non_root:
        return CREDENTIAL_ROOTS + CODEX_SENSITIVE_PATHS + bbx_internal_roots()
    return CREDENTIAL_ROOTS


def is_in_mother_repo(cwd):
    directory = Path(cwd).expanduser().resolve()
    return any(
        (parent / MOTHER_REPO_MARKER).is_file() and (parent / "plugin").is_dir()
        for parent in (directory, *directory.parents)
    )


def is_doctor_authorized(cwd, env=None):
    env = os.environ if env is None else env
    return (
        env.get("BBX_DOCTOR_ALLOW", "").strip().lower() in ("1", "true", "yes")
        or bool(env.get("CODEX_BLACKBOX_LOG_DIR", "").strip())
        or is_in_mother_repo(cwd)
    )


_LOCK_PATH = r"""(?:"[^"\r\n]+"|'[^'\r\n]+'|[^\s\]"'][^\s\]]*)"""
LOCK_RE = re.compile(
    r"\[SUBAGENT_LOCK\s+role=(?P<role>worker|reviewer|squad_lead)"
    r"\s+task=(?P<task>[A-Za-z0-9_.-]+)"
    rf"\s+wt=(?P<wt>{_LOCK_PATH})"
    rf"(?:\s+repo=(?P<repo>{_LOCK_PATH}))?\]"
)
SYS_MSG_LOCK_RE = re.compile(
    r"<SYSTEM_MESSAGE>\s*\[Message\][^\n]*?\bcontent=(" + LOCK_RE.pattern + ")"
)
SUBAGENT_ENVELOPE_RE = re.compile(r"<SYSTEM_MESSAGE>\s*\[Message\][^\n]*?\bsender=", re.S)


def _common_workspace(workspace: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", workspace, "worktree", "list", "--porcelain", "-z"],
            capture_output=True, check=True, timeout=1,
        )
    except (OSError, subprocess.SubprocessError):
        return workspace
    first = result.stdout.partition(b"\x00")[0]
    prefix = b"worktree "
    return os.path.realpath(os.fsdecode(first[len(prefix):])) if first.startswith(prefix) else workspace


def workspace_root(workspace: str) -> str:
    """Identify the primary worktree for a checkout, or resolve a plain folder."""
    return _common_workspace(os.path.realpath(os.path.expanduser(workspace)))


def resolve_workspace_entry(workspace: str, workspaces: dict) -> Tuple[str, Optional[dict]]:
    ws_real = os.path.realpath(os.path.expanduser(workspace))
    primary = _common_workspace(ws_real)
    # The exact path can still carry a legacy setting if the primary has no entry.
    return primary, workspaces.get(primary, workspaces.get(ws_real))


def workspace_config_dir() -> str:
    cfg_override = os.environ.get("CODEX_BLACKBOX_CONFIG_DIR", "").strip()
    return os.path.realpath(os.path.expanduser(cfg_override or BBX_CONFIG_ROOT))


def workspace_log_dir() -> str:
    """Resolve the workspace log directory without creating it."""
    override = os.environ.get("CODEX_BLACKBOX_LOG_DIR", "").strip()
    return os.path.abspath(os.path.expanduser(override or BBX_LOG_ROOT))


def read_workspace_state(path: str) -> dict:
    """Read one atomic snapshot and validate its envelope and entries."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return {"workspaces": {}}
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Workspace state is not a regular file")
        with open(fd, encoding="utf-8", closefd=False) as stream:
            data = json.load(stream)
    finally:
        os.close(fd)
    workspaces = data.get("workspaces") if isinstance(data, dict) else None
    if not isinstance(workspaces, dict) or any(not isinstance(entry, dict) for entry in workspaces.values()):
        raise ValueError("Invalid workspace state entries")
    return data


def _resolve_workspace_flag(workspace, resolver, default):
    """Consult the primary worktree only when some entry overrides the default."""
    if not workspace:
        return False
    try:
        path = os.path.join(workspace_config_dir(), "workspace_state.json")
        workspaces = read_workspace_state(path)["workspaces"]
    except (OSError, ValueError, RecursionError):
        return False
    if not any(resolver(entry) != default for entry in workspaces.values()):
        return default
    _, entry = resolve_workspace_entry(workspace, workspaces)
    return resolver(entry)


def is_workspace_paused_fast(workspace: str) -> bool:
    return _resolve_workspace_flag(workspace, resolve_entry_paused, DEFAULT_WORKSPACE_PAUSED)


def _resolve_active_autopilot(entry):
    return not resolve_entry_paused(entry) and resolve_entry_autopilot(entry)


def is_workspace_autopilot_fast(workspace: str) -> bool:
    return _resolve_workspace_flag(
        workspace, _resolve_active_autopilot, DEFAULT_WORKSPACE_AUTOPILOT and not DEFAULT_WORKSPACE_PAUSED,
    )


def parse_lock_from_entry_text(text: str) -> Optional[dict]:
    text = text.lstrip()
    match = LOCK_RE.match(text) or SYS_MSG_LOCK_RE.search(text)
    if not match:
        return None
    lock = match.groupdict()
    for key in ("wt", "repo"):
        value = lock[key]
        if value and value[0] in ('"', "'"):
            lock[key] = value[1:-1]
    return lock


def has_subagent_marker(text: str) -> bool:
    s = (text or "").lstrip()
    return bool(s.startswith("[SUBAGENT_LOCK") or SUBAGENT_ENVELOPE_RE.search(s))


def authenticate_session(payload: dict) -> Tuple[str, Optional[dict], str]:
    """Grant coordinator status only for a positively identified root session."""
    transcript_path = str(payload.get("transcriptPath") or "").strip()
    identity = _authenticate_transcript(transcript_path) if transcript_path else None
    if identity is not None and identity[0] != "untrusted":
        return identity

    last_in = str(payload.get("lastUserInput") or "")
    direct_lock = parse_lock_from_entry_text(last_in)
    if direct_lock:
        return "locked", direct_lock, ""
    if identity is not None:
        return identity
    if has_subagent_marker(last_in):
        return "untrusted", None, "Malformed lock or unauthenticated subagent message."
    if last_in.strip():
        return "coordinator", None, ""
    return "untrusted", None, "Session transcript and user input are missing."


def _authenticate_transcript(transcript_path: str) -> Tuple[str, Optional[dict], str]:
    if not os.path.isfile(transcript_path):
        return "untrusted", None, "Session transcript is missing or unreadable."
    try:
        with open(transcript_path, encoding="utf-8") as transcript:
            for _ in range(15):
                line = transcript.readline()
                if not line:
                    break
                step = json.loads(line)
                if not isinstance(step, dict):
                    break
                kind = step.get("type")
                if kind == "PLANNER_RESPONSE":
                    break
                if kind not in ("USER_INPUT", "SYSTEM_MESSAGE"):
                    continue
                content = str(step.get("content") or "")
                lock = parse_lock_from_entry_text(content)
                if lock:
                    return "locked", lock, ""
                if has_subagent_marker(content) or (
                    kind == "SYSTEM_MESSAGE" and "[SUBAGENT_LOCK" in content
                ):
                    return "untrusted", None, "Session transcript lacks a valid subagent lock."
                if kind == "USER_INPUT":
                    return "coordinator", None, ""
    except (OSError, ValueError):
        return "untrusted", None, "Session transcript is unreadable or malformed."
    return "untrusted", None, "Session lacks positive root USER_INPUT authentication."
