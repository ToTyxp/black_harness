"""Host environment parsing and subprocess isolation."""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from ipaddress import ip_address
import os
from pathlib import Path
from typing import Literal

from vocab import BbxError, TEMP_FAILURE_EXIT_CODE

RUNS_HOME_SUBDIR = ".gemini-codex-runs"
DEFAULT_CONFIG_DIR = "~/.config/bbx-runtime"
DEFAULT_LOG_DIR = f"~/{RUNS_HOME_SUBDIR}/logs"
OutputProfile = Literal["cli", "mcp"]


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def resolve_host_home(env: Mapping[str, str] | None = None) -> Path:
    home = _env(env).get("HOME")
    return (Path(home) if home else Path.home()).resolve()


def _host_path(raw: str, env: Mapping[str, str] | None) -> Path:
    path = Path(raw)
    if path.parts[:1] == ("~",):
        path = resolve_host_home(env).joinpath(*path.parts[1:])
    return path.expanduser().resolve()


def resolve_cache_dir(subdir: str, env: Mapping[str, str] | None = None) -> Path:
    """Resolve one managed cache root without creating it."""
    if (not isinstance(subdir, str) or not subdir.strip() or subdir in (".", "..")
            or "/" in subdir or "\\" in subdir or "\0" in subdir):
        raise ValueError("Expected a single cache directory name")
    source = _env(env)
    base = source.get("BBX_CACHE_DIR", "").strip() or source.get("XDG_CACHE_HOME", "").strip() or "~/.cache"
    return _host_path(base, env) / subdir


def resolve_releases_dir(env: Mapping[str, str] | None = None) -> Path:
    raw = _env(env).get("BBX_RELEASES_DIR", "").strip() or f"~/{RUNS_HOME_SUBDIR}/releases"
    return _host_path(raw, env)


def resolve_plugins_dir(env: Mapping[str, str] | None = None) -> Path:
    raw = _env(env).get("BBX_PLUGINS_DIR", "").strip() or "~/.gemini/config/plugins"
    return _host_path(raw, env)


def resolve_smoke_tmpdir(env: Mapping[str, str] | None = None) -> Path | None:
    """Leave the parent selection to TemporaryDirectory when no override is set."""
    raw = _env(env).get("BBX_SMOKE_TMPDIR", "").strip()
    return _host_path(raw, env) if raw else None


def runtime_dirs(env: Mapping[str, str] | None = None) -> tuple[str, str]:
    """Keep home expansion deferred until the caller resolves a path."""
    source = _env(env)
    return (source.get("BBX_CONFIG_DIR", "").strip() or DEFAULT_CONFIG_DIR,
            source.get("BBX_LOG_DIR", "").strip() or DEFAULT_LOG_DIR)


def resolve_config_dir(env: Mapping[str, str] | None = None) -> Path:
    return Path(runtime_dirs(env)[0]).expanduser().resolve()


def resolve_log_dir(env: Mapping[str, str] | None = None) -> Path:
    return Path(runtime_dirs(env)[1]).expanduser().resolve()


def resolve_runtime_bin_override(env: Mapping[str, str] | None = None) -> str | None:
    return _env(env).get("BBX_RUNTIME_BIN", "").strip() or None


def consume_output_profile(env: MutableMapping[str, str] | None = None) -> OutputProfile:
    source = os.environ if env is None else env
    profile = source.pop("BBX_OUTPUT_PROFILE", "cli")
    if profile not in ("cli", "mcp"):
        raise ValueError("Invalid BBX_OUTPUT_PROFILE")
    return profile


def resolve_codex_home(explicit: str | Path | None = None, *, home: Path | None = None,
                       env: Mapping[str, str] | None = None) -> Path:
    path = Path(explicit or _env(env).get("CODEX_HOME") or "~/.codex")
    if home is not None and path.parts[:1] == ("~",):
        path = home.joinpath(*path.parts[1:])
    return path.expanduser().resolve()


def resolve_codex_bin(env: Mapping[str, str] | None = None) -> str:
    return os.path.expanduser(_env(env).get("CODEX_BIN") or "codex")


def resolve_loopback_proxy(env: Mapping[str, str] | None = None) -> tuple[str, int]:
    source = _env(env)
    raw = source.get("BBX_PROXY_HOST", "127.0.0.1").strip()
    if raw.startswith("[") and raw.endswith("]") and ":" in raw:
        raw = raw[1:-1]
    try:
        address = ip_address(raw)
        if not address.is_loopback or "%" in raw:
            raise ValueError("BBX_PROXY_HOST must be a literal loopback IP address without a scope ID")
        port = int(source.get("BBX_PROXY_PORT", "18795"))
        if not 1 <= port <= 65535:
            raise ValueError("BBX_PROXY_PORT must be between 1 and 65535")
    except ValueError as exc:
        raise BbxError("preflight", "invalid_proxy_config", str(exc), exit_code=TEMP_FAILURE_EXIT_CODE) from exc
    return str(address), port


def clean_git_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    return {key: value for key, value in _env(base).items() if not key.startswith("GIT_")}
