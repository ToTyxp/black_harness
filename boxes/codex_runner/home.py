"""Loopback preflight and the private app-server environment."""

from collections.abc import Callable
from contextlib import suppress
from hashlib import sha256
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

from contracts.runner_contract import DEFAULT_SERVICE_TIER_PREFERENCE, VALID_REASONING_EFFORTS
from vocab.errors import BbxError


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
        checker(host, port, 1)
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


def native_config_digest(config: Path | None = None) -> str:
    home = (config / "codex-home") if config is not None else None
    user_home = Path.home()
    source = Path(os.environ.get("CODEX_HOME") or user_home / ".codex").expanduser().resolve()
    native = _load_native_defaults(source) if source != home else {}
    payload = json.dumps(native, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return sha256(payload).hexdigest()


def models_cache_supports_preferred_tier(
    cache_path: Path,
    model: str | None = None,
    preferred: str | None = None,
) -> bool:
    """Return whether an existing Codex models_cache.json confirms the preferred top speed tier."""
    target_tier = (preferred if preferred is not None else (
        DEFAULT_SERVICE_TIER_PREFERENCE[0] if DEFAULT_SERVICE_TIER_PREFERENCE else ""
    )).strip().lower()
    if not target_tier or not cache_path.is_file():
        return False
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return False
    models = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(models, list) or not models:
        return False
    matched = False
    for entry in models:
        if not isinstance(entry, dict):
            continue
        names = {
            value.strip()
            for key in ("slug", "id", "model")
            if isinstance(value := entry.get(key), str) and value.strip()
        }
        if model and model not in names:
            continue
        matched = True
        tiers: set[str] = set()
        for key in ("additional_speed_tiers", "additionalSpeedTiers"):
            values = entry.get(key)
            if isinstance(values, list):
                tiers.update(v.strip().lower() for v in values if isinstance(v, str) and v.strip())
        for key in ("service_tiers", "serviceTiers"):
            values = entry.get(key)
            if isinstance(values, list):
                tiers.update(
                    tid.strip().lower()
                    for item in values
                    if isinstance(item, dict) and isinstance(tid := item.get("id"), str) and tid.strip()
                )
        for key in ("default_service_tier", "defaultServiceTier"):
            value = entry.get(key)
            if isinstance(value, str) and value.strip():
                tiers.add(value.strip().lower())
        if target_tier in tiers:
            return True
    return False if matched or model else False


def _prune_degraded_models_cache(home: Path, model: str | None) -> None:
    """Keep a healthy models_cache.json across restarts, but remove corrupt or degraded caches."""
    cache_path = home / MODELS_CACHE_FILE
    if cache_path.exists() and not models_cache_supports_preferred_tier(cache_path, model):
        cache_path.unlink(missing_ok=True)


def _covers_any(candidate: Path, targets: tuple[Path, ...]) -> bool:
    if not targets:
        return False
    forms = {candidate.absolute()}
    with suppress(OSError, RuntimeError):
        forms.add(candidate.resolve())
    return any(target == form or target.is_relative_to(form) for form in forms for target in targets)


def _bin_paths(codex_bin: str | None) -> tuple[Path, ...]:
    if not codex_bin:
        return ()
    raw = Path(codex_bin).expanduser()
    paths = [raw.absolute()]
    with suppress(OSError, RuntimeError):
        resolved = raw.resolve()
        if resolved not in paths:
            paths.append(resolved)
    return tuple(paths)


def prepare_home(
    config: Path,
    proxy: dict[str, str],
    denied_paths: tuple[str, ...] | list[str] = (),
    *,
    codex_bin: str | None = None,
) -> Path:
    home = config / "codex-home"
    private_directory(home)
    user_home = Path.home()
    source = Path(os.environ.get("CODEX_HOME") or user_home / ".codex").expanduser().resolve()
    native = _load_native_defaults(source) if source != home else {}
    if source != home:
        _copy_auth(source, home)
    write_private(home / ".env", proxy_settings(proxy))
    denied_set = {
        str(config),
        *(str(source / name) for name in ("auth.json", ".env", "config.toml", "proxy-switcher-backups")),
    }
    for raw in denied_paths:
        if isinstance(raw, str) and raw.strip():
            expanded = Path(user_home / raw[2:] if raw.startswith("~/") else raw).expanduser()
            denied_set.add(str(expanded))
    # Never block the isolated codex-home itself or any ancestor of the codex binary/symlink target.
    denied_set.discard(str(home))
    protected_bins = _bin_paths(codex_bin)
    if protected_bins:
        denied_set = {p for p in denied_set if not _covers_any(Path(p), protected_bins)}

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
    ])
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
        if not key.lower().endswith("_proxy") and not key.startswith(("CODEX_BLACKBOX_", "BBX_POOL_"))
    }
    return {**env, **proxy, "CODEX_HOME": str(home)}
