"""Loopback preflight and the private app-server environment."""

from collections.abc import Callable
from contextlib import suppress
from hashlib import sha256
import ipaddress
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import tempfile

from vocab.errors import BbxError


ProxyCheck = Callable[[str, int, int], None]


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


def prepare_home(config: Path, proxy: dict[str, str], denied_paths: tuple[str, ...] | list[str] = ()) -> Path:
    home = config / "codex-home"
    private_directory(home)
    user_home = Path.home()
    source = Path(os.environ.get("CODEX_HOME") or user_home / ".codex").expanduser().resolve()
    if source != home:
        _copy_auth(source, home)
    write_private(home / ".env", proxy_settings(proxy))
    denied_set = {str(config), str(source)}
    for raw in denied_paths:
        if isinstance(raw, str) and raw.strip():
            expanded = Path(user_home / raw[2:] if raw.startswith("~/") else raw).expanduser()
            denied_set.add(str(expanded))
    # Never block the isolated codex-home itself so Codex can read its own config.toml/.env/auth.json
    denied_set.discard(str(home))
    text = (
        'cli_auth_credentials_store = "file"\n'
        'web_search = "disabled"\n'
        '[analytics]\nenabled = false\n'
        '[skills.bundled]\nenabled = false\n'
        '[shell_environment_policy]\ninherit = "core"\n'
    )
    for profile in ("bbx_readonly", "bbx_workspace"):
        text += f'[permissions.{profile}.filesystem]\n":root" = "read"\n'
        if profile == "bbx_workspace":
            text += '":project_roots" = { "." = "write" }\n'
        for path in sorted(denied_set):
            text += f'{json.dumps(path, ensure_ascii=False)} = "none"\n'
    write_private(home / "config.toml", text.encode())
    return home


def child_environment(home: Path, proxy: dict[str, str]) -> dict[str, str]:
    env = {
        key: value for key, value in os.environ.items()
        if not key.lower().endswith("_proxy") and not key.startswith(("CODEX_BLACKBOX_", "BBX_POOL_"))
    }
    return {**env, **proxy, "CODEX_HOME": str(home)}
