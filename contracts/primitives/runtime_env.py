"""Host environment parsing and subprocess isolation."""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
import fcntl
from hashlib import sha256
from ipaddress import ip_address
import os
from pathlib import Path
import sys
from typing import Literal

from vocab import BbxError, TEMP_FAILURE_EXIT_CODE

RUNS_HOME_SUBDIR = ".gemini-codex-runs"
DEFAULT_PLUGINS_DIR = "~/.gemini/config/plugins"
DEFAULT_CONFIG_DIR = "~/.config/bbx-runtime"
DEFAULT_LOG_DIR = f"~/{RUNS_HOME_SUBDIR}/logs"
OutputProfile = Literal["cli", "mcp"]


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def resolve_host_home(env: Mapping[str, str] | None = None) -> Path:
    """Keep HOME aliases visible to callers that validate both lexical and real paths."""
    home = _env(env).get("HOME")
    return (Path(home) if home else Path.home()).absolute()


def expand_host_user(raw: str, home: Path) -> str:
    """Keep the literal spelling of shell operands, including empty strings and slashes."""
    if raw == "~" or raw.startswith("~/"):
        return str(home) + raw[1:]
    return os.path.expanduser(raw)


def toolchain_env(writable_root: Path, env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build PATH and cache overrides only. The caller owns the writable root."""
    home = resolve_host_home(env)
    paths = _env(env).get("PATH", os.defpath).split(os.pathsep)
    for entry in ("/opt/homebrew/bin", "/usr/local/bin", "~/.local/bin", "~/.cargo/bin",
                  "~/go/bin", "~/.bun/bin", "~/.moon/bin", "~/Library/pnpm", "~/.local/share/mise/shims"):
        path = expand_host_user(entry, home)
        if path not in paths:
            paths.append(path)
    root = writable_root.resolve()
    caches = {
        "CARGO_TARGET_DIR": "cargo-target",
        "GOCACHE": "go",
        "GOMODCACHE": "go-mod",
        "XDG_CACHE_HOME": "xdg",
        "UV_CACHE_DIR": "uv",
        "PIP_CACHE_DIR": "pip",
        "npm_config_cache": "npm",
        "pnpm_config_store_dir": "pnpm-store",
        "npm_config_store_dir": "pnpm-store",
        "YARN_CACHE_FOLDER": "yarn",
        "YARN_GLOBAL_FOLDER": "yarn-global",
    }
    return {"PATH": os.pathsep.join(paths), **{key: str(root / name) for key, name in caches.items()}}


def expand_host_path(raw: str | Path, env: Mapping[str, str] | None = None, *, home: Path | None = None) -> Path:
    """Expand the home prefix while retaining relative paths and final symlinks."""
    path = Path(raw)
    if path.parts[:1] == ("~",):
        return (home or resolve_host_home(env)).joinpath(*path.parts[1:])
    return path.expanduser()


def resolve_canonical_path(path: str | os.PathLike[str]) -> Path:
    """Recover Darwin's directory spelling while preserving uncreated components."""
    resolved = expand_host_path(Path(path)).resolve(strict=False)
    if sys.platform != "darwin" or not hasattr(fcntl, "F_GETPATH"):
        return resolved
    cur = resolved
    while not cur.is_dir():
        if cur == cur.parent:
            return resolved
        cur = cur.parent
    try:
        fd = os.open(cur, os.O_RDONLY | os.O_DIRECTORY)
        try:
            raw = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
        finally:
            os.close(fd)
    except OSError:
        return resolved
    return Path(os.fsdecode(raw.partition(b"\0")[0])) / resolved.relative_to(cur)


def resolve_cache_dir(subdir: str, env: Mapping[str, str] | None = None) -> Path:
    """Resolve one managed cache root without creating it."""
    if (not isinstance(subdir, str) or not subdir.strip() or subdir in (".", "..")
            or "/" in subdir or "\\" in subdir or "\0" in subdir):
        raise ValueError("Expected a single cache directory name")
    source = _env(env)
    base = source.get("BBX_CACHE_DIR", "").strip() or source.get("XDG_CACHE_HOME", "").strip() or "~/.cache"
    return expand_host_path(base, env).resolve() / subdir


def resolve_pool_socket_path(config: Path, short_root: Path = Path("/tmp")) -> Path:
    """Identify the Unix endpoint without creating a directory or reading pool state."""
    path = config / "pool.sock"
    if len(os.fsencode(path)) <= 100:
        return path
    identity = str(os.getuid()).encode() + os.fsencode(config.resolve())
    return short_root / ("bbx-runner-" + sha256(identity).hexdigest()[:16]) / path.name


def resolve_releases_dir(env: Mapping[str, str] | None = None) -> Path:
    raw = _env(env).get("BBX_RELEASES_DIR", "").strip() or f"~/{RUNS_HOME_SUBDIR}/releases"
    return expand_host_path(raw, env).resolve()


def verify_current_snapshot(runtime_root: Path) -> None:
    """Require an installed runtime to belong to its release tree's active snapshot."""
    resolved = runtime_root.resolve()
    if resolved.name != "bbx-runtime":
        return
    current = resolved.parents[1] / "current"
    try:
        active = current.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise BbxError("release", "STALE_SNAPSHOT", "Retry through releases/current") from exc
    if active != resolved.parent:
        raise BbxError("release", "STALE_SNAPSHOT", "Retry through releases/current")


def resolve_plugins_dir(env: Mapping[str, str] | None = None) -> Path:
    raw = _env(env).get("BBX_PLUGINS_DIR", "").strip() or DEFAULT_PLUGINS_DIR
    return expand_host_path(raw, env).resolve()


def resolve_smoke_tmpdir(env: Mapping[str, str] | None = None) -> Path | None:
    """Leave the parent selection to TemporaryDirectory when no override is set."""
    raw = _env(env).get("BBX_SMOKE_TMPDIR", "").strip()
    return expand_host_path(raw, env).resolve() if raw else None


def runtime_dirs(env: Mapping[str, str] | None = None) -> tuple[str, str]:
    """Keep home expansion deferred until the caller resolves a path."""
    source = _env(env)
    return (source.get("BBX_CONFIG_DIR", "").strip() or DEFAULT_CONFIG_DIR,
            source.get("BBX_LOG_DIR", "").strip() or DEFAULT_LOG_DIR)


def resolve_config_dir(env: Mapping[str, str] | None = None) -> Path:
    return expand_host_path(runtime_dirs(env)[0], env).resolve()


def sandbox_prefix(kind: str, config_dir: Path) -> str:
    """Partition shared cache entries by canonical pool configuration root."""
    return f"{kind}-{sha256(os.fsencode(config_dir.resolve())).hexdigest()}-"


def _current_worktree(root: Path) -> Path:
    for directory in (root, *root.parents):
        marker = directory / ".git"
        if marker.is_dir() or marker.is_file():
            return directory
    return root


def resolve_primary_worktree(repo: Path) -> Path:
    """Follow Git's worktree pointers without launching a subprocess."""
    directory = _current_worktree(repo.resolve())
    marker = directory / ".git"
    if not marker.is_file():
        return directory
    prefix, _, target = marker.read_text().rstrip("\r\n").partition(": ")
    if prefix != "gitdir" or not target:
        raise ValueError(f"Invalid gitfile: {marker}")
    gitdir = directory / target
    common = gitdir / "commondir"
    if not common.is_file():
        return directory
    path = common.read_text().rstrip("\r\n")
    if not path:
        raise ValueError(f"Empty commondir: {common}")
    return (gitdir / path).resolve().parent


def lead_binding_paths(repo: Path, primary: Path) -> tuple[Path, ...]:
    """Include the exact stable-release operand and verified Git worktree roots."""
    resolved = repo.resolve()
    paths = {primary, _current_worktree(resolved), repo, resolved}
    registry = primary / ".git/worktrees"
    if registry.is_dir():
        for entry in registry.iterdir():
            if entry.is_symlink() or not entry.is_dir():
                continue
            try:
                target = (entry / "gitdir").read_text().rstrip("\r\n")
                marker = entry / target
                if marker.name != ".git" or not marker.is_file():
                    continue
                prefix, _, pointer = marker.read_text().rstrip("\r\n").partition(": ")
                if prefix != "gitdir" or not pointer or (marker.parent / pointer).resolve() != entry:
                    continue
                linked = marker.parent.resolve()
                if resolve_primary_worktree(linked) == primary:
                    paths.add(linked)
            except FileNotFoundError:
                continue
    return tuple(sorted(paths))


def lead_binding_keys(paths: tuple[Path, ...], instance_id: str) -> tuple[str, ...]:
    """Hash each spelling verbatim to preserve stable-release session keys."""
    return tuple(sorted({sha256(f"{path}\0{instance_id}".encode()).hexdigest() for path in paths}))


def resolve_log_dir(env: Mapping[str, str] | None = None) -> Path:
    return expand_host_path(runtime_dirs(env)[1], env).resolve()


def resolve_runtime_bin_override(env: Mapping[str, str] | None = None) -> str | None:
    return _env(env).get("BBX_RUNTIME_BIN", "").strip() or None


def anchor_runtime_paths(env: MutableMapping[str, str]) -> None:
    """Bind relative overrides to the launch directory without following symlinks."""
    for key in ("BBX_RUNTIME_BIN", "BBX_CONFIG_DIR", "BBX_LOG_DIR", "BBX_RELEASES_DIR",
                "BBX_PLUGINS_DIR", "BBX_CACHE_DIR", "BBX_SMOKE_TMPDIR"):
        raw = env.get(key, "").strip()
        if raw and not raw.startswith(("/", "~")):
            env[key] = str(Path(raw).absolute())

    # Codex preserves whitespace and looks up bare executable names on PATH.
    for key in ("CODEX_HOME", "CODEX_BIN"):
        raw = env.get(key, "")
        if key == "CODEX_BIN" and os.sep not in raw:
            continue
        if raw and not raw.startswith(("/", "~")):
            env[key] = os.path.join(os.getcwd(), raw)


def consume_output_profile(env: MutableMapping[str, str] | None = None) -> OutputProfile:
    source = os.environ if env is None else env
    profile = source.pop("BBX_OUTPUT_PROFILE", "cli")
    if profile not in ("cli", "mcp"):
        raise ValueError("Invalid BBX_OUTPUT_PROFILE")
    return profile


def resolve_codex_home(explicit: str | Path | None = None, *, home: Path | None = None,
                       env: Mapping[str, str] | None = None) -> Path:
    raw = explicit or _env(env).get("CODEX_HOME") or "~/.codex"
    return expand_host_path(raw, env, home=home).resolve()


def resolve_codex_bin(env: Mapping[str, str] | None = None) -> str:
    raw = _env(env).get("CODEX_BIN") or "codex"
    return expand_host_user(raw, resolve_host_home(env)) if raw.startswith("~") else raw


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
