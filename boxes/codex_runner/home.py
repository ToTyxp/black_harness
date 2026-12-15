"""Loopback preflight and the private app-server environment."""

from collections.abc import Callable
from contextlib import suppress
from hashlib import file_digest, sha256
import ipaddress
import json
import math
import os
from pathlib import Path
import shutil
import socket
import stat
import tempfile
import tomllib

from contracts.guard_contract import get_guard_policy
from contracts.model_policy import VALID_REASONING_EFFORTS
from vocab.errors import BbxError


from ._defaults import PROXY_CONNECT_TIMEOUT_SEC
from .model_tiers import PREFERRED_TIER, model_tiers, supports_tier


ProxyCheck = Callable[[str, int, int], None]
MODELS_CACHE_FILE = "models_cache.json"

_INHERITED_SCALAR_KEYS = (
    "model",
    "model_provider",
    "model_reasoning_effort",
    "model_reasoning_summary",
    "model_verbosity",
    "service_tier",
    "profile",
    "oss_provider",
    "chatgpt_base_url",
    "openai_base_url",
)
_INHERITED_TABLE_KEYS = ("model_providers", "profiles")


def private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise OSError(f"Expected an owned directory at {path}")
    if stat.S_IMODE(info.st_mode) != 0o700:
        path.chmod(0o700)


def write_private(path: Path, data: bytes) -> None:
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def executable() -> str:
    name = os.path.expanduser(os.environ.get("CODEX_BIN") or "codex")
    path = shutil.which(name)
    if path is None:
        raise BbxError("preflight", "codex_cli_unavailable", f"Codex executable not found: {name}", exit_code=77)
    return str(Path(path).absolute())


def _check_proxy(host: str, port: int, timeout: int) -> None:
    with socket.create_connection((host, port), timeout=timeout):
        pass


def proxy_preflight(check: ProxyCheck | None = None) -> dict[str, str]:
    raw = os.environ.get("BBX_PROXY_HOST", "127.0.0.1").strip()
    if raw.startswith("[") and raw.endswith("]") and ":" in raw:
        raw = raw[1:-1]
    try:
        address = ipaddress.ip_address(raw)
        if not address.is_loopback or "%" in raw:
            raise ValueError("BBX_PROXY_HOST must be a literal loopback IP address without a scope ID")
        port = int(os.environ.get("BBX_PROXY_PORT", "18795"))
        if not 1 <= port <= 65535:
            raise ValueError("BBX_PROXY_PORT must be between 1 and 65535")
    except ValueError as exc:
        raise BbxError("preflight", "invalid_proxy_config", str(exc), exit_code=75) from exc

    host = str(address)
    try:
        checker = _check_proxy if check is None else check
        checker(host, port, PROXY_CONNECT_TIMEOUT_SEC)
    except OSError as exc:
        raise BbxError("preflight", "proxy_port_unreachable", str(exc), exit_code=75) from exc

    endpoint = f"[{host}]:{port}" if address.version == 6 else f"{host}:{port}"
    values = {
        "http_proxy": f"http://{endpoint}", "https_proxy": f"http://{endpoint}",
        "all_proxy": f"socks5h://{endpoint}", "no_proxy": "localhost,127.0.0.1,::1",
    }
    return {form: value for key, value in values.items() for form in (key.upper(), key)}


def proxy_settings(proxy: dict[str, str]) -> bytes:
    return "".join(f"{key}={value}\n" for key, value in sorted(proxy.items())).encode()


def proxy_digest(proxy: dict[str, str]) -> str:
    return sha256(proxy_settings(proxy)).hexdigest()


def _copy_auth(source: Path, home: Path) -> None:
    original, target = source / "auth.json", home / "auth.json"
    with suppress(FileNotFoundError, PermissionError):
        with original.open("rb") as stream:
            metadata = os.fstat(stream.fileno())
            if not target.exists() or target.stat().st_mtime_ns < metadata.st_mtime_ns:
                write_private(target, stream.read())


def _toml_key(key: str) -> str:
    return key if key and all(ch.isalnum() or ch in "-_" for ch in key) else json.dumps(key, ensure_ascii=False)


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Non-finite float in TOML")
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    return json.dumps(str(value), ensure_ascii=False)


def _emit_table(lines: list[str], path: tuple[str, ...], mapping: dict[str, object]) -> None:
    scalars = [(k, v) for k, v in mapping.items() if not isinstance(v, dict)]
    subtables = [(k, v) for k, v in mapping.items() if isinstance(v, dict)]
    if path and (scalars or not subtables):
        lines.append(f"[{'.'.join(_toml_key(part) for part in path)}]")
    for k, v in scalars:
        lines.append(f"{_toml_key(str(k))} = {_toml_value(v)}")
    for k, v in subtables:
        _emit_table(lines, (*path, str(k)), v)


def _load_native_defaults(source: Path) -> dict[str, object]:
    cfg_path = source / "config.toml"
    with suppress(OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            extracted: dict[str, object] = {}
            for key in _INHERITED_SCALAR_KEYS:
                if key in raw and not isinstance(raw[key], dict):
                    extracted[key] = raw[key]
            for key in _INHERITED_TABLE_KEYS:
                if isinstance(raw.get(key), dict):
                    extracted[key] = raw[key]
            return extracted
    return {}


def _effective_native_value(home: Path, key: str) -> object:
    native = _load_native_defaults(home)
    profile = native.get("profile")
    profiles = native.get("profiles")
    if isinstance(profile, str) and isinstance(profiles, dict):
        selected = profiles.get(profile)
        if isinstance(selected, dict) and key in selected:
            return selected[key]
    return native.get(key)


def inherited_effort(home: Path) -> str | None:
    effort = _effective_native_value(home, "model_reasoning_effort")
    return effort if isinstance(effort, str) and effort in VALID_REASONING_EFFORTS else None


def inherited_model(home: Path) -> str | None:
    model = _effective_native_value(home, "model")
    return model.strip() if isinstance(model, str) and model.strip() else None


def source_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()


def _path_forms(path: Path) -> tuple[str, str]:
    return os.path.abspath(path), os.path.realpath(path)


def pool_denied_paths(config: Path, host_paths: frozenset[str]) -> tuple[str, ...]:
    """Bind the shared profile to the host and both homes, independent of the turn checkout."""
    source = source_home()
    paths = [config, *(source / name for name in get_guard_policy().paths.codex_home_sensitive_entries)]
    denied = set(host_paths)
    denied.update(form for path in paths for form in _path_forms(path))
    return tuple(sorted(denied))


def native_config_digest(config: Path, denied_paths: tuple[str, ...]) -> str:
    source = source_home()
    native = _load_native_defaults(source) if source != config / "codex-home" else {}
    approval = None
    with suppress(FileNotFoundError):
        fd = os.open(config / "approval_policy.json", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("Expected a regular approval policy file")
            approval = file_digest(stream, "sha256").hexdigest()
    payload = json.dumps([str(source), native, denied_paths, approval], sort_keys=True).encode()
    return sha256(payload).hexdigest()


def models_cache_supports_preferred_tier(
    cache_path: Path,
    model: str | None = None,
    preferred: str | None = None,
) -> bool:
    """Return whether the native cache confirms the preferred speed tier for the target model."""
    target_tier = (PREFERRED_TIER if preferred is None else preferred).strip().lower()
    if not target_tier or not cache_path.is_file():
        return False
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    models = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(models, list):
        return False
    for entry in models:
        if not isinstance(entry, dict):
            continue
        names = {
            value.strip()
            for key in ("slug", "id", "model")
            if isinstance(value := entry.get(key), str) and value.strip()
        }
        if (not model or model in names) and supports_tier(model_tiers(entry, cached=True), target_tier):
            return True
    return False


def _prune_degraded_models_cache(home: Path, model: str | None) -> None:
    """Keep a healthy models_cache.json across restarts, but remove corrupt or degraded caches."""
    cache_path = home / MODELS_CACHE_FILE
    if cache_path.exists() and not models_cache_supports_preferred_tier(cache_path, model):
        cache_path.unlink(missing_ok=True)


def _covers_any(candidate: Path, targets: tuple[Path, ...]) -> bool:
    return any(target.is_relative_to(form) for form in _path_forms(candidate) for target in targets)


def checked_bin_paths(config: Path, codex_bin: str | None) -> tuple[Path, ...]:
    if not codex_bin:
        return ()
    raw = Path(codex_bin).expanduser()
    # A directory alias can hide a launcher inside config even when its final target is outside.
    paths = (Path(os.path.abspath(raw)), raw.parent.resolve() / raw.name, raw.resolve())
    if _covers_any(config, paths):
        raise ValueError("Codex executable must be outside config_dir")
    return paths


def prepare_home(
    config: Path,
    proxy: dict[str, str],
    denied_paths: tuple[str, ...] | list[str] = (),
    *,
    codex_bin: str | None = None,
) -> Path:
    protected_bins = checked_bin_paths(config, codex_bin)
    home = config / "codex-home"
    private_directory(home)
    source = source_home()
    native = _load_native_defaults(source) if source != home else {}
    if source != home:
        _copy_auth(source, home)
    write_private(home / ".env", proxy_settings(proxy))
    denied_set = {str(Path(path).expanduser()) for path in denied_paths}
    denied_set.discard(str(home))
    if protected_bins:
        denied_set = {p for p in denied_set if not _covers_any(Path(p), protected_bins)}
    denied_set.update(_path_forms(config))

    lines: list[str] = [
        'default_permissions = "bbx_readonly"',
        'cli_auth_credentials_store = "file"',
        'web_search = "disabled"',
    ]
    for key in _INHERITED_SCALAR_KEYS:
        if key in native:
            lines.append(f"{_toml_key(key)} = {_toml_value(native[key])}")
    for key in _INHERITED_TABLE_KEYS:
        table = native.get(key)
        if isinstance(table, dict) and table:
            _emit_table(lines, (key,), table)
    lines.extend([
        "[agents]",
        "max_threads = 4",
        "max_depth = 1",
        "[analytics]",
        "enabled = false",
        "[skills.bundled]",
        "enabled = false",
        "[shell_environment_policy]",
        'inherit = "core"',
        "[shell_environment_policy.set]",
    ])
    for key, value in get_guard_policy().sandboxes["readonly"].env_set.items():
        lines.append(f"{_toml_key(key)} = {_toml_value(value)}")
    lines.extend(["[permissions.bbx_readonly.network]", "enabled = false"])
    lines.append("[permissions.bbx_readonly.filesystem]")
    lines.append('":root" = "read"')
    for path in sorted(denied_set):
        lines.append(f'{json.dumps(path, ensure_ascii=False)} = "none"')
    write_private(home / "config.toml", ("\n".join(lines) + "\n").encode("utf-8"))
    _prune_degraded_models_cache(home, inherited_model(home))
    return home


def child_environment(home: Path, proxy: dict[str, str]) -> dict[str, str]:
    env = {
        key: value for key, value in os.environ.items()
        if not key.lower().endswith("_proxy") and key not in {"BBX_CONFIG_DIR", "BBX_LOG_DIR"}
    }
    return {**env, **proxy, "CODEX_HOME": str(home)}
