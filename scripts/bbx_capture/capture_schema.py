"""Process-safe, redacted JSONL capture for the BBX tools."""

from collections.abc import Mapping
from datetime import datetime, timezone
import errno
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import uuid

SCHEMA_VERSION = "bbx.capture.v1"
LAYERS = frozenset({
    # Keep gateway_net readable for existing bundles and proxy preflight evidence.
    "host_hook", "worktree_promote", "codex_rpc", "gateway_net",
    "git_hook", "transcript", "rehearsal",
})
CLOSED_PROXY_PROBE = {"exit_code": 1, "phase": "preflight", "reason": "proxy_port_unreachable",
                      "telemetry_exit_code": 75}
REDACTED = "[REDACTED]"
_SECRET_KEYS = {"TOKENS", "SMTP_PASS", "PASSWORD", "APIKEY", "ACCESSTOKEN", "REFRESHTOKEN", "IDTOKEN"}
_SECRET_SUFFIXES = ("_TOKEN", "_SECRET", "_KEY", "_PASSWORD")
_AUTH_FIELDS = {"auth_json", "auth_json_content", "auth_json_raw", "auth_contents", "auth_raw"}
_AUTH_HEADERS = {"authorization", "proxy-authorization"}
_ASSIGNMENT = re.compile(r"^([ \t]*(?:export[ \t]+)?)([a-z_][\w]*)([ \t]*=[ \t]*)([^\r\n]*)",
                         re.IGNORECASE | re.MULTILINE)
_INLINE_SECRET = re.compile(
    r"""(?<![\w-])(["']?(?:api[_-]?key|(?:access|refresh|id)[_-]?token|password|smtp[_-]pass|"""
    r"""[\w-]+[_-](?:key|token|secret|password))["']?\s*[:=]\s*)"""
    r"""(?:"(?!\[REDACTED\]")(?:\\[^\r\n]|[^"\\\r\n])*"|'(?!\[REDACTED\]')(?:\\[^\r\n]|[^'\\\r\n])*'"""
    r"""|(?!\[REDACTED\])[^\s"',;}\]]+)""", re.IGNORECASE,
)
_BASIC_PREFIX = r"Basic\s+"
_BASIC_TOKEN = r"[a-z0-9._~+/-]+=*"
_BASIC_VALUE = re.compile(rf"(^\s*{_BASIC_PREFIX}){_BASIC_TOKEN}", re.IGNORECASE)
_BASIC_HEADER = re.compile(rf"(\bAuthorization[\"']?\s*:\s*[\"']?{_BASIC_PREFIX}){_BASIC_TOKEN}", re.IGNORECASE)
_BEARER = re.compile(r"(\bBearer[ \t]+)[^\s\"',;<>\\]+", re.IGNORECASE)
_SK_TOKEN = re.compile(r"\bsk-[a-zA-Z0-9_-]+")
_PRIVATE_KEY_BEGIN = re.compile(r"-----BEGIN ([A-Z0-9 ]*PRIVATE KEY)-----")
_JSON_LINE = re.compile(r"^[ \t]*[\[{][^\r\n]*", re.MULTILINE)
_SYSTEM_PATHS = {Path(p) for p in ("/", "/tmp", "/var/tmp", "/dev/shm")}
_SHARED_DIRECTORIES = _SYSTEM_PATHS | {p.resolve() for p in _SYSTEM_PATHS}


def proxy_health_ok(value):
    return (isinstance(value, dict) and value.keys() == {"cli", "proxy"}
            and all(flag is True for flag in value.values()))


def loopback_proxy_env(host, port):
    """Return the capture contract's exact proxy map for a loopback endpoint."""
    if not isinstance(host, str) or type(port) is not int or not 1 <= port <= 65535:
        return None
    if host.lower() == "localhost":
        authority = host
    else:
        unbracketed = host[1:-1] if host.startswith("[") and host.endswith("]") else host
        try:
            address = ipaddress.ip_address(unbracketed)
        except ValueError:
            return None
        if not address.is_loopback:
            return None
        authority = f"[{unbracketed}]" if address.version == 6 else unbracketed
    values = {"HTTP_PROXY": f"http://{authority}:{port}", "HTTPS_PROXY": f"http://{authority}:{port}",
              "ALL_PROXY": f"socks5h://{authority}:{port}", "NO_PROXY": "localhost,127.0.0.1,::1"}
    return {**values, **{key.lower(): value for key, value in values.items()}}


def _secret_key(key):
    normalized = key.upper().replace("-", "_")
    return normalized in _SECRET_KEYS or normalized.endswith(_SECRET_SUFFIXES)


def _redact_json_text(value):
    try:
        decoded = json.loads(value)
    except (ValueError, RecursionError):
        return None
    sanitized, changed = redact_secrets(decoded)
    if changed and sanitized != decoded:
        return json.dumps(sanitized, ensure_ascii=False)
    return value


def _redact_private_keys(text, end):
    parts = []
    offset = 0
    while True:
        if end is None:
            begin = _PRIVATE_KEY_BEGIN.search(text, offset)
            if begin is None:
                parts.append(text[offset:])
                return "".join(parts), None
            parts.append(text[offset:begin.start()])
            offset = begin.end()
            end = f"-----END {begin[1]}-----"
        parts.append(REDACTED)
        stop = text.find(end, offset)
        if stop == -1:
            return "".join(parts), end
        offset = stop + len(end)
        end = None


def _mask_value(match):
    return match[1] + REDACTED


def _redact_plain_text(value):
    def assignment(match):
        prefix, key, separator, _ = match.groups()
        if _secret_key(key):
            return prefix + key + separator + REDACTED
        return match[0]

    value = _ASSIGNMENT.sub(assignment, value)
    value = _INLINE_SECRET.sub(_mask_value, value)
    value = _BASIC_HEADER.sub(_mask_value, value)
    value = _BEARER.sub(_mask_value, value)
    return _SK_TOKEN.sub(REDACTED, value)


def redact_text(value, private_key_end=None):
    """Redact text and return any PEM closing delimiter pending for the next frame."""
    # Raw fallback streams and output files can embed serialized protocol objects.
    if private_key_end is None and value.lstrip().startswith(("{", "[")):
        if (sanitized := _redact_json_text(value)) is not None:
            return sanitized, None
    text, private_key_end = _redact_private_keys(value, private_key_end)
    parts = []
    offset = 0
    for match in _JSON_LINE.finditer(text):
        if (sanitized := _redact_json_text(match[0])) is not None:
            parts.append(_redact_plain_text(text[offset:match.start()]))
            parts.append(sanitized)
            offset = match.end()
    parts.append(_redact_plain_text(text[offset:]))
    return "".join(parts), private_key_end


def _redact_field(key, value):
    name = key.lower()
    if _secret_key(key) or (name in _AUTH_FIELDS and value not in (None, False, True, "", {})):
        return REDACTED, True
    if name in _AUTH_HEADERS and isinstance(value, str):
        cleaned, _ = redact_text(_BASIC_VALUE.sub(_mask_value, value))
        return cleaned, cleaned != value
    return redact_secrets(value)


def redact_secrets(value):
    """Return a JSON-compatible copy with sensitive fields and text masked."""
    if isinstance(value, Mapping):
        sanitized = {}
        changed = False
        for key, item in value.items():
            if isinstance(key, str):
                cleaned, hidden = _redact_field(key, item)
                clean_key, _ = redact_text(key)
                hidden |= clean_key != key
                key = clean_key
            else:
                cleaned, hidden = redact_secrets(item)
            sanitized[key] = cleaned
            changed |= hidden
        return sanitized, changed
    if isinstance(value, (list, tuple)):
        items = [redact_secrets(item) for item in value]
        return [item for item, _ in items], any(hidden for _, hidden in items)
    if isinstance(value, str):
        cleaned, _ = redact_text(value)
        return cleaned, cleaned != value
    return value, False


def redact_env(env):
    return redact_secrets(dict(env))


def capture_ids():
    return {key: os.environ.get(f"BBX_CAPTURE_{key.upper()}")
            for key in ("run_id", "dispatch_id", "session_id")}


def _last_seq(fd, size):
    if size == 0:
        return 0
    if os.pread(fd, 1, size - 1) != b"\n":
        raise ValueError("Capture log ends in an incomplete frame")
    offset = size - 1
    chunks = []
    while offset:
        start = max(0, offset - 8192)
        chunk = os.pread(fd, offset - start, start)
        separator = chunk.rfind(b"\n")
        chunks.append(chunk[separator + 1:])
        if separator >= 0:
            break
        offset = start
    last = json.loads(b"".join(reversed(chunks)))
    seq = last.get("seq") if isinstance(last, dict) else None
    if type(seq) is not int or seq < 1:
        raise ValueError("Capture log has an invalid sequence")
    return seq


def _open_parent(path):
    if path in _SHARED_DIRECTORIES and path.resolve() in _SHARED_DIRECTORIES:
        return os.open(path.resolve(), os.O_RDONLY | os.O_DIRECTORY)
    # Create intermediate directories with private permissions too.
    try:
        path.mkdir(mode=0o700)
    except FileNotFoundError:
        parent = _open_parent(path.parent)
        os.close(parent)
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
    except FileExistsError:
        pass
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchmod(fd, 0o700)
    except BaseException:
        os.close(fd)
        raise
    return fd


class CaptureWriter:
    """Append complete frames under an exclusive lock on the capture file."""

    def __init__(self, path, *, identify_rpc_connection=True):
        self.path = Path(path).absolute()
        self.connection_id = uuid.uuid4().hex if identify_rpc_connection else None

    def write(self, layer, event, payload, *, run_id=None, dispatch_id=None,
              session_id=None, rpc_id=None, thread_id=None, turn_id=None, redacted=False):
        if layer not in LAYERS:
            raise ValueError(f"Unknown capture layer: {layer}")
        frame = {
            "schema": SCHEMA_VERSION, "layer": layer, "event": event,
            "run_id": run_id, "dispatch_id": dispatch_id, "session_id": session_id,
            "rpc_id": rpc_id, "thread_id": thread_id, "turn_id": turn_id,
            "payload": payload,
        }
        if self.connection_id and layer == "codex_rpc" and event in {"rpc_in", "rpc_out"}:
            frame["connection_id"] = self.connection_id
        frame, hidden = redact_secrets(frame)
        parent = _open_parent(self.path.parent)
        try:
            fd = os.open(self.path.name, os.O_RDWR | os.O_APPEND | os.O_CREAT |
                         os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
        finally:
            os.close(parent)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
                raise OSError(errno.EINVAL, "Capture destination must be a regular, unlinked-to file")
            os.fchmod(fd, 0o600)
            frame.update(seq=_last_seq(fd, opened.st_size) + 1,
                         ts=datetime.now(timezone.utc).isoformat(),
                         redacted=bool(redacted or hidden))
            data = memoryview((json.dumps(frame, ensure_ascii=True, allow_nan=False) + "\n").encode())
            try:
                while data:
                    data = data[os.write(fd, data):]
            except OSError:
                os.ftruncate(fd, opened.st_size)
                raise
        finally:
            os.close(fd)
        return frame


def _read_home_file(path, auth_stat):
    try:
        candidate = path.lstat()
        if not stat.S_ISREG(candidate.st_mode) or (auth_stat and os.path.samestat(candidate, auth_stat)):
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno in {errno.ENOENT, errno.ELOOP}:
            return None
        raise
    with os.fdopen(fd, "r", encoding="utf-8", newline="") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or (auth_stat and os.path.samestat(opened, auth_stat)):
            return None
        return stream.read()


def _summarize_catalog(raw):
    if raw is None:
        return None
    try:
        catalog = json.loads(raw)
    except ValueError:
        return None
    models = catalog.get("models") if isinstance(catalog, dict) else None
    if not isinstance(models, list) or not models or not all(isinstance(model, dict) for model in models):
        return None
    return {
        "model_count": len(models),
        "all_text_only": all(model.get("input_modalities") == ["text"] for model in models),
        **{f"{name}_usage_disabled": all(
            model.get(f"include_{name}_usage_instructions", False) is False for model in models
        ) for name in ("skills", "plugin", "apps")},
    }


def _snapshot_home(home_dir):
    home = Path(home_dir)
    config = home / "config.toml"
    catalog = home / "catalog_sanitized.json"
    auth = home / "auth.json"
    try:
        auth_stat = auth.stat()
    except FileNotFoundError:
        auth_stat = None
    env = {}
    for line in (_read_home_file(home / ".env", auth_stat) or "").splitlines():
        line = line.strip().removeprefix("export ")
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip()
    cleaned_env, hidden = redact_env(env)
    return {
        "prepared": config.exists() or catalog.exists(),
        "config_toml": _read_home_file(config, auth_stat),
        "catalog_sanitized": _summarize_catalog(_read_home_file(catalog, auth_stat)),
        "env": cleaned_env,
        "has_skills_dir": (home / "skills").is_dir(),
        "has_memories_dir": (home / "memories").is_dir(),
        "has_auth_json": auth_stat is not None or auth.is_symlink(),
    }, hidden


def snapshot_codex_home(home_dir):
    """Inspect prepared Codex configuration, using only metadata for auth.json."""
    snapshot, _ = _snapshot_home(home_dir)
    return snapshot


def record_codex_home(writer, home_dir, **ids):
    home = Path(home_dir)
    if (home / "config.toml").exists() or (home / "catalog_sanitized.json").exists():
        snapshot, hidden = _snapshot_home(home)
        if snapshot["prepared"]:
            writer.write("codex_rpc", "codex_home_snapshot", snapshot, redacted=hidden, **ids)
