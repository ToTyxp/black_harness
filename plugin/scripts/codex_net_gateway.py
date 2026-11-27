#!/usr/bin/env python3
"""Ultra-thin loopback smart proxy gateway for Codex CLI & Desktop (SG/AU Geo-Fence).

Guarantees:
1. Loopback-only dual data listeners sharing one probe cache:
   - desktop_port: honors CAS-versioned `desktop_mode`;
     locked modes fail-closed when the chosen upstream is unavailable or outside SG/AU.
   - bridge_port: hardwired to `auto` so background plugin runs stay unaffected by desktop locks.
2. Strict entry surface: accepts ONLY domain-based `HTTP CONNECT` and `SOCKS5 CONNECT (ATYP=0x03)`;
   explicitly rejects plain HTTP proxy requests (405) and raw IP / Fake-IP literals (198.18.0.0/15, loopback, etc.).
3. Clean-room same-protocol probing: child `/usr/bin/curl` runs with a 2-key env allowlist (`PATH`, `LANG`)
   verifying both `chatgpt.com/cdn-cgi/trace` (`loc` in the immutable `HARD_ALLOWED_COUNTRIES`)
   and unauthenticated HTTPS reachability of `chatgpt.com/backend-api/codex/responses` over the same dial scheme.
4. Active tunnels trigger periodic refreshes. Traffic can also trigger a background refresh after the
   last check exceeds the soft TTL. New tunnels require successful verification within the hard TTL.
   Policy changes and revalidation evict invalid tunnels and block invalid in-flight dials from committing.
5. Control socket (`0600` AF_UNIX `ctl.sock`) verifies peer UID via BSD `getpeereid` and pairs with one-time
   data-port `probe_token` self-checks to prevent port-hijack or stale-instance confusion.
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import ctypes
import dataclasses
import fcntl
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import plistlib
import re
import secrets
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit
from xml.parsers.expat import ExpatError

PLUGIN_ROOT = str(Path(__file__).resolve().parents[1])
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)

from guards.defaults import (  # noqa: E402
    ALLOWED_EXIT_COUNTRIES,
    DEFAULT_BRIDGE_PORT,
    DEFAULT_DESKTOP_GATEWAY_BUDGET_MS as DEFAULT_DESKTOP_GATEWAY_BUDGET_MS,
    DEFAULT_DESKTOP_PORT,
    DEFAULT_GATEWAY_PROBE_BUDGET_MS,
    GATEWAY_LAUNCHD_LABEL,
    GATEWAY_MODES,
    validate_launchd_label,
)

LOOPBACK_IPV4 = "127.0.0.1"
LOOPBACK_IPV6 = "::1"
HARD_ALLOWED_COUNTRIES = ALLOWED_EXIT_COUNTRIES
VALID_MODES = GATEWAY_MODES
LAUNCHD_LABEL = GATEWAY_LAUNCHD_LABEL
SELFCHECK_HOST = "gateway-selfcheck.invalid"
SELFCHECK_PORT = 443
TRACE_URL = "https://chatgpt.com/cdn-cgi/trace"
WS_PROBE_URL = "https://chatgpt.com/backend-api/codex/responses"

SOFT_TTL_SEC = 30.0
HARD_TTL_SEC = 60.0
ACTIVE_REFRESH_INTERVAL_SEC = 20.0
DIAL_TIMEOUT_SEC = 6.0
WS_DEGRADE_TTL_SEC = 60.0
GATEWAY_LOG_LIMIT = 256 * 1024

DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
LOOPBACK_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})
FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")
ACCEPTABLE_WS_HTTP_CODES = frozenset({101, 200, 204, 400, 401, 403, 404, 405, 426})
_TX_ID_UNSET = object()


class GatewayError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ProtocolRejectError(GatewayError):
    pass


def format_host_port(host: str, port: int) -> str:
    clean = host.strip().strip("[]")
    authority = f"[{clean}]" if ":" in clean else clean
    return f"{authority}:{int(port)}"


def format_proxy_url(scheme: str, host: str, port: int) -> str:
    return f"{scheme}://{format_host_port(host, port)}"


def script_sha256(path: Optional[str] = None) -> str:
    target = os.path.realpath(path or __file__)
    h = hashlib.sha256()
    with open(target, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def is_loopback_host(host: str) -> bool:
    if not host:
        return False
    cleaned = host.strip().strip("[]").rstrip(".").lower()
    if cleaned in LOOPBACK_NAMES or cleaned.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(cleaned)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            return ip.ipv4_mapped.is_loopback
        return ip.is_loopback
    except ValueError:
        return False


def validate_bind_loopback(host: str) -> str:
    cleaned = host.strip().strip("[]")
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError as exc:
        raise GatewayError("invalid_bind_host", f"Gateway must bind a literal loopback IP, got {host!r}") from exc
    if not ip.is_loopback:
        raise GatewayError("non_loopback_bind_forbidden", f"Refusing non-loopback bind address {host!r}")
    return str(ip)


def normalize_allowed_countries(raw: Any) -> Tuple[str, ...]:
    if isinstance(raw, str):
        items = [x.strip().upper() for x in raw.split(",") if x.strip()]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = [str(x).strip().upper() for x in raw if str(x).strip()]
    else:
        allowed = ",".join(sorted(HARD_ALLOWED_COUNTRIES))
        raise GatewayError("invalid_allow_countries", f"allow_countries must be a non-empty subset of {allowed}")
    unique = tuple(sorted(set(items)))
    if not unique:
        raise GatewayError("invalid_allow_countries", "allow_countries cannot be empty")
    illegal = set(unique) - HARD_ALLOWED_COUNTRIES
    if illegal:
        raise GatewayError(
            "allow_countries_exceeds_hard_cap",
            f"Requested countries {sorted(illegal)} violate immutable cap {sorted(HARD_ALLOWED_COUNTRIES)}",
        )
    return unique


def validate_tx_id(tx_id: Any) -> Optional[str]:
    if tx_id is not None and (not isinstance(tx_id, str) or not tx_id.strip()):
        raise GatewayError("invalid_tx_id", "Transaction ID must be a non-empty string or null")
    return tx_id


def validate_target_domain_port(raw_host: str, raw_port: Any) -> Tuple[str, int]:
    """Accept registered domain names only; reject raw IPs, Fake-IPs (198.18.0.0/15), and loopback."""
    if isinstance(raw_port, bool):
        raise ProtocolRejectError("invalid_port", "Invalid target port")
    try:
        port = int(raw_port)
    except (TypeError, ValueError) as exc:
        raise ProtocolRejectError("invalid_port", "Invalid target port") from exc
    if not (1 <= port <= 65535):
        raise ProtocolRejectError("invalid_port", f"Port out of range: {port}")

    host = str(raw_host or "").strip()
    if host.startswith("[") and host.endswith("]"):
        raise ProtocolRejectError("ip_literal_forbidden", "IPv6 literal targets are forbidden; domain required")
    host = host.rstrip(".")
    lower = host.lower()
    if not host or any(ch in host for ch in " \t\r\n/@\\"):
        raise ProtocolRejectError("invalid_domain", "Malformed target hostname")
    if is_loopback_host(lower) or lower.endswith(".local"):
        raise ProtocolRejectError("loopback_target_forbidden", "Loopback/local targets are forbidden")

    try:
        ip = ipaddress.ip_address(lower)
        if ip in FAKE_IP_NET:
            raise ProtocolRejectError("fake_ip_forbidden", f"Fake-IP literal {lower} rejected; use remote DNS")
        raise ProtocolRejectError("ip_literal_forbidden", f"Raw IP literal {lower} rejected; domain required")
    except ValueError:
        pass

    if lower == SELFCHECK_HOST:
        return lower, port
    if not DOMAIN_RE.fullmatch(host) or lower.endswith(".invalid"):
        raise ProtocolRejectError("invalid_domain", f"Rejected non-DNS hostname: {host!r}")
    return lower, port


def clean_gateway_proxy_env(host: str, port: int) -> Dict[str, str]:
    """Construct the exact 8-key Codex proxy map with locked loopback-only NO_PROXY."""
    http_ep = format_proxy_url("http", host, port)
    socks_ep = format_proxy_url("socks5h", host, port)
    bypass = ",".join(("localhost", LOOPBACK_IPV4, LOOPBACK_IPV6))
    return {
        "HTTP_PROXY": http_ep,
        "http_proxy": http_ep,
        "HTTPS_PROXY": http_ep,
        "https_proxy": http_ep,
        "ALL_PROXY": socks_ep,
        "all_proxy": socks_ep,
        "NO_PROXY": bypass,
        "no_proxy": bypass,
    }


def _check_not_in_worktree_or_runs(target_real: str, home_real: str) -> None:
    runs_real = os.path.realpath(os.path.join(home_real, ".gemini-codex-runs"))
    if target_real == runs_real or target_real.startswith(runs_real + os.sep):
        raise GatewayError(
            "unsafe_config_dir",
            f"Gateway config directory ({target_real}) must not reside inside ~/.gemini-codex-runs",
        )
    cur = Path(target_real)
    for parent in [cur, *cur.parents]:
        git_marker = parent / ".git"
        if git_marker.exists():
            raise GatewayError(
                "unsafe_config_dir",
                f"Gateway config directory ({target_real}) must not reside inside a Git repository/worktree ({parent})",
            )


def resolve_gateway_dir(config_dir_override: Optional[str] = None) -> Path:
    home_real = os.path.realpath(os.path.expanduser("~"))
    raw_cfg = (config_dir_override or os.environ.get("CODEX_BLACKBOX_CONFIG_DIR") or "").strip()
    base = Path(os.path.expanduser(raw_cfg)) if raw_cfg else (Path(home_real) / ".config" / "codex-blackbox")
    if base.is_symlink():
        raise GatewayError("unsafe_config_dir", f"Config root cannot be a symlink: {base}")
    base_real = Path(os.path.realpath(str(base)))
    gw_dir = base_real / "gateway"
    if gw_dir.is_symlink():
        raise GatewayError("unsafe_config_dir", f"Gateway dir cannot be a symlink: {gw_dir}")
    directories = (base_real, gw_dir)
    for directory in directories:
        _check_not_in_worktree_or_runs(str(directory), home_real)

    for directory in directories:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = directory.lstat()
        if info.st_uid != os.getuid() or not stat.S_ISDIR(info.st_mode):
            raise GatewayError("unsafe_config_dir", f"Not a directory owned by current user: {directory}")
    for directory in directories:
        os.chmod(directory, 0o700)
    return gw_dir


def atomic_write_json(path: Path, payload: Dict[str, Any], mode: int = 0o600) -> None:
    data = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _atomic_write_bytes(path, data, mode)


def _atomic_write_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    if path.is_symlink():
        raise GatewayError("symlink_forbidden", f"Refusing to write symlink {path}")
    fd, tmp = tempfile.mkstemp(prefix=".gw-tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, str(path))
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def append_gateway_error_log(gw_dir, event, detail=None):
    """Append one local JSON diagnostic, keeping only complete lines within the limit."""
    row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event}
    if detail is not None:
        row["detail"] = detail
    try:
        if gw_dir.is_symlink():
            return
        line = (json.dumps(row, separators=(",", ":"), default=str) + "\n").encode()
        if len(line) > GATEWAY_LOG_LIMIT:
            row.update(event=str(event)[:300], detail=str(detail)[:2048])
            line = (json.dumps(row, separators=(",", ":")) + "\n").encode()
        fd = os.open(gw_dir / "gateway.log", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(fd, "r+b") as stream:
            metadata = os.fstat(fd)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                return
            fcntl.flock(fd, fcntl.LOCK_EX)
            os.fchmod(fd, 0o600)
            size = stream.seek(0, os.SEEK_END)
            complete = True
            if size:
                stream.seek(-1, os.SEEK_END)
                complete = stream.read(1) == b"\n"
            room = GATEWAY_LOG_LIMIT - len(line)
            if size > room or not complete:
                offset = max(0, size - room)
                if offset:
                    stream.seek(offset - 1)
                    if stream.read(1) != b"\n":
                        stream.readline(room)
                else:
                    stream.seek(0)
                tail = stream.read(room)
                tail = tail[:tail.rfind(b"\n") + 1]
                stream.seek(0)
                stream.write(tail)
                stream.truncate()
            stream.write(line)
    except (OSError, ValueError):
        pass


def _bind_unix_socket_any_depth(sock_path: Path) -> socket.socket:
    """Bind AF_UNIX socket safely even when directory path exceeds 104-byte sun_path limit."""
    if sock_path.is_symlink() or sock_path.exists():
        sock_path.unlink()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    raw = str(sock_path)
    prev_cwd = os.getcwd()
    try:
        if len(raw.encode("utf-8")) < 96:
            s.bind(raw)
        else:
            os.chdir(str(sock_path.parent))
            s.bind("./" + sock_path.name)
        os.chmod(str(sock_path), 0o600)
        s.listen(32)
        return s
    except Exception:
        s.close()
        raise
    finally:
        try:
            os.chdir(prev_cwd)
        except OSError:
            pass


def _connect_unix_socket_any_depth(sock_path: Path, timeout: float = 2.0) -> socket.socket:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    raw = str(sock_path)
    prev_cwd = os.getcwd()
    try:
        if len(raw.encode("utf-8")) < 96:
            s.connect(raw)
        else:
            os.chdir(str(sock_path.parent))
            s.connect("./" + sock_path.name)
        return s
    except Exception:
        s.close()
        raise
    finally:
        try:
            os.chdir(prev_cwd)
        except OSError:
            pass


_LIBC: Optional[ctypes.CDLL] = None


def verify_unix_peer_uid(sock: socket.socket) -> None:
    """Enforce peer effective UID == os.getuid() using BSD/Darwin getpeereid."""
    global _LIBC
    if sys.platform == "darwin":
        if _LIBC is None:
            _LIBC = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        euid = ctypes.c_uint32(0xFFFFFFFF)
        egid = ctypes.c_uint32(0xFFFFFFFF)
        rc = _LIBC.getpeereid(sock.fileno(), ctypes.byref(euid), ctypes.byref(egid))
        if rc != 0 or int(euid.value) != os.getuid():
            raise GatewayError("peer_uid_mismatch", "Rejected control socket connection from unauthorized UID")
    elif hasattr(socket, "SO_PEERCRED"):
        import struct

        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _, uid, _ = struct.unpack("3i", creds)
        if uid != os.getuid():
            raise GatewayError("peer_uid_mismatch", "Rejected control socket connection from unauthorized UID")


@dataclasses.dataclass(frozen=True)
class UpstreamCandidate:
    name: str
    label: str
    host: str
    port: int
    dial_scheme: str  # "socks5h" or "http"
    source: str

    @property
    def endpoint(self) -> Tuple[str, int, str]:
        return self.host, self.port, self.dial_scheme

    @property
    def proxy_url(self) -> str:
        return format_proxy_url(self.dial_scheme, self.host, self.port)


@dataclasses.dataclass
class UpstreamHealth:
    candidate: UpstreamCandidate
    eligible: bool = False
    loc: str = ""
    colo: str = ""
    latency_ms: float = 99999.0
    wss_ok: bool = False
    reason: str = "unprobed"
    verified_at: float = 0.0  # monotonic timestamp
    checked_at: float = 0.0  # monotonic timestamp
    degraded_until: float = 0.0

    def is_fresh(self, now: float, ttl: float = HARD_TTL_SEC) -> bool:
        return self.verified_at > 0.0 and (now - self.verified_at) <= ttl

    def is_checked_fresh(self, now: float, ttl: float = SOFT_TTL_SEC) -> bool:
        return self.checked_at > 0.0 and (now - self.checked_at) <= ttl

    def is_eligible(self, now: float, allow_countries: FrozenSet[str]) -> bool:
        return self.eligible and self.loc in allow_countries and self.is_fresh(now)

    def to_public_dict(self, now: float, allow_countries: FrozenSet[str] = HARD_ALLOWED_COUNTRIES) -> Dict[str, Any]:
        return {
            "name": self.candidate.name,
            "label": self.candidate.label,
            "endpoint": format_host_port(self.candidate.host, self.candidate.port),
            "dial_scheme": self.candidate.dial_scheme,
            "eligible": self.is_eligible(now, allow_countries),
            "loc": self.loc,
            "colo": self.colo,
            "latency_ms": round(self.latency_ms, 1) if self.latency_ms < 90000 else None,
            "wss_ok": self.wss_ok,
            "degraded": now < self.degraded_until,
            "reason": self.reason,
            "age_sec": round(now - self.verified_at, 2) if self.verified_at > 0 else None,
        }


def _scalar_yaml(text: str, key: str) -> Optional[str]:
    found: List[str] = []
    pat = re.compile(r"^" + re.escape(key) + r"\s*:\s*(.*?)\s*$")
    for line in text.splitlines():
        m = pat.match(line)
        if m:
            val = re.split(r"\s+#", m.group(1), maxsplit=1)[0].strip()
            if len(val) >= 2 and val[0] in ("'", '"') and val[-1] == val[0]:
                val = val[1:-1]
            found.append(val)
    if len(found) > 1:
        return None
    return found[0] if found else None


def _loopback_from_binding(binding: Optional[str]) -> Optional[str]:
    if binding in (None, "", "*", "0.0.0.0"):
        return LOOPBACK_IPV4
    if binding in ("::", "[::]"):
        return LOOPBACK_IPV6
    cleaned = str(binding).strip().strip("[]")
    if is_loopback_host(cleaned):
        return LOOPBACK_IPV4 if cleaned.lower() == "localhost" else cleaned
    return None


def _parse_scutil_global(raw: str) -> Dict[str, str]:
    structured = re.search(r"^\s*<dictionary>\s*\{\s*$", raw, re.M) is not None
    fields: Dict[str, str] = {}
    depth = 0
    for line in raw.splitlines():
        stripped = line.strip()
        if re.search(r"<(?:dictionary|array)>\s*\{\s*$", stripped):
            depth += 1
            continue
        if stripped == "}":
            depth -= 1
            continue
        if not structured or depth == 1:
            m = re.match(r"^\s*([A-Za-z]+)\s*:\s*(.*?)\s*$", line)
            if m:
                fields[m.group(1)] = m.group(2)
    return fields


def discover_upstreams(
    excluded_loopback_ports: Set[int],
    home: Optional[Path] = None,
    allow_test_upstreams: bool = False,
    test_upstreams_spec: Optional[str] = None,
    scutil_raw: Optional[str] = None,
) -> List[UpstreamCandidate]:
    """Discover standard local proxy ports while strictly filtering gateway self-loops."""

    def _is_self_loop(h: str, p: int) -> bool:
        return is_loopback_host(h) and int(p) in excluded_loopback_ports

    candidates: List[UpstreamCandidate] = []
    seen_endpoints: Dict[Tuple[str, int, str], str] = {}

    if allow_test_upstreams and test_upstreams_spec:
        raw_items = json.loads(test_upstreams_spec)
        for item in raw_items:
            name = str(item["name"])
            host = str(item.get("host", LOOPBACK_IPV4))
            port = int(item["port"])
            scheme = str(item.get("dial_scheme", "socks5h"))
            if scheme not in ("socks5h", "http"):
                raise GatewayError("invalid_dial_scheme", f"Unsupported dial_scheme: {scheme}")
            if _is_self_loop(host, port):
                continue
            candidates.append(
                UpstreamCandidate(
                    name=name,
                    label=str(item.get("label", name)),
                    host=host,
                    port=port,
                    dial_scheme=scheme,
                    source="test_spec",
                )
            )
        return candidates

    user_home = Path(home or Path.home())

    # 1. Xingyun (Vortex)
    vx_path = user_home / "Library/Application Support/xingyun/vortex.json"
    try:
        if vx_path.is_file():
            vx = json.loads(vx_path.read_text(encoding="utf-8"))
            if isinstance(vx, dict) and str(vx.get("proxy_port", "")).isdigit():
                port = int(vx["proxy_port"])
                if 1 <= port <= 65535 and not _is_self_loop(LOOPBACK_IPV4, port):
                    cand = UpstreamCandidate("xingyun", "星云", LOOPBACK_IPV4, port, "socks5h", str(vx_path))
                    candidates.append(cand)
                    seen_endpoints[(LOOPBACK_IPV4, port, "socks5h")] = "xingyun"
    except (OSError, ValueError, TypeError):
        pass

    # 2. Clash Verge Rev
    cv_path = user_home / "Library/Application Support/io.github.clash-verge-rev.clash-verge-rev/clash-verge.yaml"
    try:
        if cv_path.is_file():
            cv_txt = cv_path.read_text(encoding="utf-8")
            port_s = _scalar_yaml(cv_txt, "mixed-port")
            bind_host = _loopback_from_binding(_scalar_yaml(cv_txt, "bind-address"))
            if port_s and port_s.isdigit() and bind_host:
                port = int(port_s)
                if 1 <= port <= 65535 and not _is_self_loop(bind_host, port):
                    cand = UpstreamCandidate("clash", "Clash", bind_host, port, "socks5h", str(cv_path))
                    candidates.append(cand)
                    seen_endpoints[(bind_host, port, "socks5h")] = "clash"
    except (OSError, ValueError):
        pass

    # 3. macOS System Proxy (scutil --proxy), deduplicated & self-loop guarded
    try:
        if scutil_raw is None:
            res = subprocess.run(
                ["/usr/sbin/scutil", "--proxy"],
                capture_output=True,
                text=True,
                timeout=3,
                env={"PATH": "/usr/sbin:/usr/bin:/bin", "LANG": "C.UTF-8"},
            )
            raw_sc = res.stdout if res.returncode == 0 else ""
        else:
            raw_sc = scutil_raw
        fields = _parse_scutil_global(raw_sc)
        if fields.get("SOCKSEnable") == "1" and fields.get("SOCKSPort", "").isdigit():
            shost = fields.get("SOCKSProxy", "").strip()
            sport = int(fields["SOCKSPort"])
            norm_h = LOOPBACK_IPV4 if shost.lower() == "localhost" else shost
            if shost and 1 <= sport <= 65535 and not _is_self_loop(norm_h, sport):
                if (norm_h, sport, "socks5h") not in seen_endpoints:
                    candidates.append(
                        UpstreamCandidate("system", "系统代理", norm_h, sport, "socks5h", "scutil --proxy")
                    )
        elif fields.get("HTTPSEnable") == "1" and fields.get("HTTPSPort", "").isdigit():
            hhost = fields.get("HTTPSProxy", "").strip()
            hport = int(fields["HTTPSPort"])
            norm_h = LOOPBACK_IPV4 if hhost.lower() == "localhost" else hhost
            if hhost and 1 <= hport <= 65535 and not _is_self_loop(norm_h, hport):
                if (norm_h, hport, "socks5h") not in seen_endpoints and (norm_h, hport, "http") not in seen_endpoints:
                    candidates.append(
                        UpstreamCandidate("system", "系统代理", norm_h, hport, "http", "scutil --proxy")
                    )
    except (OSError, subprocess.SubprocessError, ValueError):
        pass

    return candidates


def probe_single_upstream_sync(
    cand: UpstreamCandidate,
    allow_countries: FrozenSet[str],
    deadline_mono: float,
    allow_test_upstreams: bool = False,
    test_ca_bundle: Optional[str] = None,
    trace_url: str = TRACE_URL,
    ws_probe_url: str = WS_PROBE_URL,
) -> UpstreamHealth:
    """Check exit country and unauthenticated HTTPS endpoint reachability through the candidate proxy."""
    remaining = deadline_mono - time.monotonic()
    if remaining <= 0.25:
        return UpstreamHealth(cand, reason="probe_deadline_exceeded", checked_at=time.monotonic())

    # Fast local TCP reachability precheck
    tcp_cap = min(1.2, max(0.2, remaining * 0.4))
    try:
        with socket.create_connection((cand.host, cand.port), timeout=tcp_cap):
            pass
    except OSError:
        return UpstreamHealth(cand, reason="proxy_port_unreachable", checked_at=time.monotonic())

    # Strict 2-key child environment: strips SSL_CERT_FILE, CURL_CA_BUNDLE, NO_PROXY, HOME, etc.
    clean_env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
    ca_args: List[str] = []
    if allow_test_upstreams and test_ca_bundle:
        ca_args = ["--cacert", str(test_ca_bundle)]

    def _run_curl(extra_args: List[str], url: str) -> Tuple[int, str]:
        rem = deadline_mono - time.monotonic()
        if rem <= 0.2:
            return -2, ""
        conn_to = f"{min(4.5, max(0.3, rem * 0.75)):.2f}"
        max_to = f"{max(0.35, rem - 0.05):.2f}"
        cmd = [
            "/usr/bin/curl",
            "-q",
            "--silent",
            "--show-error",
            "--connect-timeout",
            conn_to,
            "--max-time",
            max_to,
            "--proxy",
            cand.proxy_url,
            "--noproxy",
            "",
            "--proto",
            "=https",
            *ca_args,
            *extra_args,
            url,
        ]
        proc = subprocess.Popen(cmd, env=clean_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            out, _ = proc.communicate(timeout=max(0.25, deadline_mono - time.monotonic()))
            return proc.returncode, out
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return -2, ""

    # Check the trace and endpoint in parallel. The endpoint can return an HTTP error such as 401.
    t_start = time.monotonic()
    ws_args = [
        "--http1.1",
        "--output",
        "/dev/null",
        "-H",
        "Connection: Upgrade",
        "-H",
        "Upgrade: websocket",
        "-H",
        "Sec-WebSocket-Version: 13",
        "-H",
        "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==",
        "-w",
        "%{http_code}:%{ssl_verify_result}",
    ]
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as sub_pool:
        fut_tr = sub_pool.submit(_run_curl, ["-w", "\n__CURL_META__=%{http_code}:%{ssl_verify_result}"], trace_url)
        fut_ws = sub_pool.submit(_run_curl, ws_args, ws_probe_url)
        rc_tr, out_tr = fut_tr.result()
        rc_ws, out_ws = fut_ws.result()
    total_ms = (time.monotonic() - t_start) * 1000.0

    if rc_tr == -2:
        return UpstreamHealth(cand, reason="probe_deadline_exceeded", checked_at=time.monotonic())
    if rc_tr != 0:
        return UpstreamHealth(cand, reason=f"trace_curl_rc_{rc_tr}", checked_at=time.monotonic())

    kv: Dict[str, str] = {}
    http_code = 0
    ssl_ok = False
    for ln in out_tr.splitlines():
        if ln.startswith("__CURL_META__="):
            parts = ln.split("=", 1)[1].split(":")
            if len(parts) == 2 and parts[0].isdigit():
                http_code = int(parts[0])
                ssl_ok = parts[1].strip() == "0"
        elif "=" in ln:
            k, v = ln.split("=", 1)
            kv[k.strip()] = v.strip()

    loc = kv.get("loc", "").upper()
    colo = kv.get("colo", "")
    if not ssl_ok or http_code != 200 or not loc:
        return UpstreamHealth(
            cand,
            eligible=False,
            loc=loc,
            colo=colo,
            reason=f"trace_invalid_http_{http_code}",
            checked_at=time.monotonic(),
        )
    if loc not in allow_countries:
        return UpstreamHealth(
            cand,
            eligible=False,
            loc=loc,
            colo=colo,
            latency_ms=total_ms,
            reason=f"geo_blocked_loc_{loc}",
            checked_at=time.monotonic(),
        )

    if rc_ws == -2:
        return UpstreamHealth(
            cand, loc=loc, colo=colo, reason="probe_deadline_exceeded", checked_at=time.monotonic()
        )
    ws_parts = out_ws.strip().split(":")
    ws_code = int(ws_parts[0]) if len(ws_parts) == 2 and ws_parts[0].isdigit() else 0
    ws_ssl_ok = len(ws_parts) == 2 and ws_parts[1].strip() == "0"
    if rc_ws != 0 or not ws_ssl_ok or ws_code not in ACCEPTABLE_WS_HTTP_CODES:
        return UpstreamHealth(
            cand,
            eligible=False,
            loc=loc,
            colo=colo,
            latency_ms=total_ms,
            wss_ok=False,
            reason=f"wss_upgrade_failed_rc_{rc_ws}_http_{ws_code}",
            checked_at=time.monotonic(),
        )

    checked_at = time.monotonic()
    return UpstreamHealth(
        cand,
        eligible=True,
        loc=loc,
        colo=colo,
        latency_ms=total_ms,
        wss_ok=True,
        reason="ok",
        verified_at=checked_at,
        checked_at=checked_at,
    )


@dataclasses.dataclass
class InflightDial:
    dial_id: int
    role: str
    upstream_name: str
    snapshot_epoch: int
    cancelled: bool = False
    upstream_writer: Optional[asyncio.StreamWriter] = None
    endpoint: Optional[Tuple[str, int, str]] = None


@dataclasses.dataclass
class ActiveTunnel:
    tunnel_id: int
    role: str
    upstream_name: str
    client_writer: asyncio.StreamWriter
    upstream_writer: asyncio.StreamWriter
    endpoint: Optional[Tuple[str, int, str]] = None


def _abort_streams(*writers: asyncio.StreamWriter) -> None:
    for writer in writers:
        writer.transport.abort()
        writer.close()


async def dial_upstream_tunnel(
    cand: UpstreamCandidate, target_host: str, target_port: int, timeout: float = DIAL_TIMEOUT_SEC
) -> Tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Open a domain-preserving tunnel (SOCKS5h ATYP=0x03 or HTTP CONNECT) to cand."""
    reader, writer = await asyncio.wait_for(asyncio.open_connection(cand.host, cand.port), timeout=timeout)
    try:
        if cand.dial_scheme == "socks5h":
            host_bytes = target_host.encode("idna")
            if len(host_bytes) > 255:
                raise ProtocolRejectError("domain_too_long", "Target domain exceeds 255 bytes")
            writer.write(b"\x05\x01\x00")
            await asyncio.wait_for(writer.drain(), timeout=timeout)
            greet = await asyncio.wait_for(reader.readexactly(2), timeout=timeout)
            if greet != b"\x05\x00":
                raise GatewayError("socks5_auth_failed", "Upstream rejected SOCKS5 no-auth greeting")
            req = (
                b"\x05\x01\x00\x03"
                + bytes([len(host_bytes)])
                + host_bytes
                + int(target_port).to_bytes(2, "big")
            )
            writer.write(req)
            await asyncio.wait_for(writer.drain(), timeout=timeout)
            hdr = await asyncio.wait_for(reader.readexactly(4), timeout=timeout)
            if hdr[0] != 0x05 or hdr[1] != 0x00:
                raise GatewayError("socks5_connect_failed", f"Upstream SOCKS5 connect error code {hdr[1]}")
            atyp = hdr[3]
            if atyp == 0x01:
                await asyncio.wait_for(reader.readexactly(4 + 2), timeout=timeout)
            elif atyp == 0x03:
                dlen = (await asyncio.wait_for(reader.readexactly(1), timeout=timeout))[0]
                await asyncio.wait_for(reader.readexactly(dlen + 2), timeout=timeout)
            elif atyp == 0x04:
                await asyncio.wait_for(reader.readexactly(16 + 2), timeout=timeout)
            else:
                raise GatewayError("socks5_bad_atyp", f"Unexpected SOCKS5 reply ATYP {atyp}")
        else:
            authority = format_host_port(target_host, target_port)
            req_http = f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\nProxy-Connection: keep-alive\r\n\r\n"
            writer.write(req_http.encode("ascii"))
            await asyncio.wait_for(writer.drain(), timeout=timeout)
            status_line = await asyncio.wait_for(reader.readline(), timeout=timeout)
            if not status_line.startswith((b"HTTP/1.1 200", b"HTTP/1.0 200")):
                raise GatewayError("http_connect_failed", "Upstream HTTP CONNECT rejected")
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=timeout)
                if line in (b"\r\n", b"\n", b""):
                    break
        return reader, writer
    except BaseException:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        raise


class GatewayEngine:
    def __init__(
        self,
        gw_dir: Path,
        bind_host: str = LOOPBACK_IPV4,
        desktop_port: int = DEFAULT_DESKTOP_PORT,
        bridge_port: int = DEFAULT_BRIDGE_PORT,
        allow_test_upstreams: bool = False,
        test_upstreams_spec: Optional[str] = None,
        test_ca_bundle: Optional[str] = None,
        trace_url: str = TRACE_URL,
        ws_probe_url: str = WS_PROBE_URL,
    ) -> None:
        self.gw_dir = gw_dir
        self.bind_host = validate_bind_loopback(bind_host)
        self.req_desktop_port = int(desktop_port)
        self.req_bridge_port = int(bridge_port)
        self.actual_desktop_port = int(desktop_port)
        self.actual_bridge_port = int(bridge_port)
        self.allow_test_upstreams = bool(allow_test_upstreams)
        self.test_upstreams_spec = test_upstreams_spec
        self.test_ca_bundle = test_ca_bundle
        self.trace_url = trace_url
        self.ws_probe_url = ws_probe_url

        self.instance_id = secrets.token_hex(16)
        self.started_at_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.code_sha256 = script_sha256()

        self.state_path = self.gw_dir / "state.json"
        self.desktop_mode = "auto"
        self.mode_revision = 1
        self.allow_countries: FrozenSet[str] = HARD_ALLOWED_COUNTRIES
        self.tx_id: Optional[str] = None
        self._load_persisted_state()

        self.epoch = 1
        self._seq = 0
        self.health_map: Dict[str, UpstreamHealth] = {}
        self._probe_outcomes: Dict[str, Tuple[bool, str, str]] = {}
        self.inflight_dials: Dict[int, InflightDial] = {}
        self.active_tunnels: Dict[int, ActiveTunnel] = {}
        self.selfcheck_tokens: Dict[str, Tuple[str, float]] = {}

        self._probe_lock: Optional[asyncio.Lock] = None
        self._bg_refresh_task: Optional[asyncio.Task[None]] = None
        self._active_loop_task: Optional[asyncio.Task[None]] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="gw-probe")

    def _next_id(self) -> int:
        self._seq += 1
        return self._seq

    def _load_persisted_state(self) -> None:
        try:
            raw = self.state_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            self._save_persisted_state(self.desktop_mode, self.mode_revision, self.allow_countries, self.tx_id)
            return
        except (OSError, UnicodeError) as exc:
            raise GatewayError("invalid_gateway_state", f"Cannot read gateway state at {self.state_path}: {exc}") from exc

        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("Gateway state must be a JSON object")
            countries = frozenset(normalize_allowed_countries(data.get("allow_countries", HARD_ALLOWED_COUNTRIES)))
            tx_id = validate_tx_id(data.get("last_tx_id", data.get("tx_id")))
        except (ValueError, GatewayError) as exc:
            raise GatewayError("invalid_gateway_state", f"Invalid gateway state at {self.state_path}: {exc}") from exc

        mode = str(data.get("desktop_mode", "auto"))
        revision = data.get("mode_revision", 1)
        if type(revision) is int and revision >= 1:
            self.mode_revision = revision
        self.desktop_mode = mode if mode in VALID_MODES else "auto"
        self.allow_countries = countries
        self.tx_id = tx_id

    def _save_persisted_state(
        self, desktop_mode: str, mode_revision: int, allow_countries: FrozenSet[str], tx_id: Optional[str]
    ) -> None:
        atomic_write_json(
            self.state_path,
            {
                "version": 1,
                "desktop_mode": desktop_mode,
                "mode_revision": mode_revision,
                "allow_countries": sorted(allow_countries),
                "tx_id": tx_id,
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
        )

    def excluded_ports(self) -> Set[int]:
        return {p for p in (self.actual_desktop_port, self.actual_bridge_port) if p > 0}

    def issue_selfcheck_tokens(self) -> Dict[str, str]:
        now = time.monotonic()
        expired = [tok for tok, (_, exp) in self.selfcheck_tokens.items() if now > exp]
        for tok in expired:
            self.selfcheck_tokens.pop(tok, None)
        out: Dict[str, str] = {}
        for role in ("desktop", "bridge"):
            tok = secrets.token_hex(16)
            self.selfcheck_tokens[tok] = (role, now + 10.0)
            out[role] = tok
        return out

    def consume_selfcheck_token(self, token: str, actual_role: str) -> bool:
        entry = self.selfcheck_tokens.pop(token, None)
        if entry is None:
            return False
        expected_role, exp = entry
        return expected_role == actual_role and time.monotonic() <= exp

    def is_upstream_currently_valid(
        self, role: str, upstream_name: str, now: float, endpoint: Optional[Tuple[str, int, str]] = None
    ) -> bool:
        if role == "desktop" and self.desktop_mode != "auto" and upstream_name != self.desktop_mode:
            return False
        h = self.health_map.get(upstream_name)
        if h is None or not h.is_eligible(now, self.allow_countries):
            return False
        return endpoint is None or h.candidate.endpoint == endpoint

    def _bump_epoch_and_evict_locked(self, *, geo_revoked: bool = False) -> int:
        """Synchronous revocation barrier: increments epoch and closes any invalidated inflight/active tunnels."""
        self.epoch += 1
        now = time.monotonic()
        cancelled = 0
        for dial in list(self.inflight_dials.values()):
            if not self.is_upstream_currently_valid(dial.role, dial.upstream_name, now, dial.endpoint):
                if not dial.cancelled:
                    cancelled += 1
                dial.cancelled = True
                if dial.upstream_writer is not None:
                    dial.upstream_writer.close()

        closed_count = 0
        for tid, tun in list(self.active_tunnels.items()):
            if not self.is_upstream_currently_valid(tun.role, tun.upstream_name, now, tun.endpoint):
                self.active_tunnels.pop(tid, None)
                _abort_streams(tun.client_writer, tun.upstream_writer)
                closed_count += 1
        if closed_count or cancelled or geo_revoked:
            append_gateway_error_log(self.gw_dir, "epoch_eviction", {
                "epoch": self.epoch, "evicted": closed_count, "cancelled_dials": cancelled, "geo_revoked": geo_revoked,
            })
        return closed_count

    def ordered_eligible_upstreams(self, role: str, now: float) -> List[UpstreamHealth]:
        mode = "auto" if role == "bridge" else self.desktop_mode
        eligible: List[UpstreamHealth] = []
        for h in self.health_map.values():
            if not self.is_upstream_currently_valid(role, h.candidate.name, now):
                continue
            if mode != "auto" and h.candidate.name != mode:
                continue
            eligible.append(h)
        eligible.sort(key=lambda item: (1 if now < item.degraded_until else 0, item.latency_ms))
        return eligible

    def needs_sync_probe(self, role: str, now: float) -> bool:
        return len(self.ordered_eligible_upstreams(role, now)) == 0

    def needs_soft_refresh(self, now: float) -> bool:
        if not self.health_map:
            return True
        return any(not h.is_checked_fresh(now) for h in self.health_map.values())

    async def refresh_probes(self, budget_sec: float = 6.5) -> Dict[str, UpstreamHealth]:
        assert self._probe_lock is not None
        deadline = time.monotonic() + max(0.4, budget_sec)
        async with self._probe_lock:
            candidates = discover_upstreams(
                excluded_loopback_ports=self.excluded_ports(),
                allow_test_upstreams=self.allow_test_upstreams,
                test_upstreams_spec=self.test_upstreams_spec,
            )
            loop = asyncio.get_running_loop()
            allow_snap = self.allow_countries
            if not candidates:
                append_gateway_error_log(self.gw_dir, "probe_failed", {"reason": "no_upstreams_discovered"})
                self.health_map.clear()
                self._probe_outcomes.clear()
                self._bump_epoch_and_evict_locked()
                return {}

            discovered = {cand.name: cand.endpoint for cand in candidates}
            retired = [name for name, health in self.health_map.items()
                       if discovered.get(name) != health.candidate.endpoint]
            if retired:
                for name in retired:
                    del self.health_map[name]
                    self._probe_outcomes.pop(name, None)
                self._bump_epoch_and_evict_locked()

            tasks = [
                loop.run_in_executor(
                    self._executor,
                    probe_single_upstream_sync,
                    cand,
                    allow_snap,
                    deadline,
                    self.allow_test_upstreams,
                    self.test_ca_bundle,
                    self.trace_url,
                    self.ws_probe_url,
                )
                for cand in candidates
            ]
            results = await asyncio.gather(*tasks)
            now_m = time.monotonic()
            new_map: Dict[str, UpstreamHealth] = {}
            outcomes = {}
            geo_revoked = False
            for res in results:
                name = res.candidate.name
                prev = self.health_map.get(name)
                if prev and prev.candidate.endpoint != res.candidate.endpoint:
                    prev = None
                outcomes[name] = (res.eligible, res.reason, res.loc)
                if prev and prev.eligible and not res.eligible and res.reason.startswith("geo_blocked_"):
                    geo_revoked = True
                res.degraded_until = prev.degraded_until if prev else 0.0
                # If a previously verified SG/AU upstream hits a transient curl timeout while still within HARD_TTL_SEC
                # (and did NOT return geo_blocked_* or port_unreachable), keep its unexpired verification window alive
                if (
                    not res.eligible
                    and prev is not None
                    and prev.eligible
                    and prev.loc in self.allow_countries
                    and prev.is_fresh(now_m, HARD_TTL_SEC)
                    and res.reason in ("probe_deadline_exceeded", "trace_curl_rc_28")
                ):
                    prev.checked_at = res.checked_at
                    new_map[name] = prev
                else:
                    new_map[name] = res
            all_unavailable = not any(h.eligible for h in new_map.values())
            failures = {name: reason for name, (eligible, reason, loc) in outcomes.items()
                        if not eligible and (all_unavailable or self._probe_outcomes.get(name) != (eligible, reason, loc))}
            if failures:
                append_gateway_error_log(self.gw_dir, "probe_failed", failures)
            self._probe_outcomes = outcomes
            self.health_map = new_map
            self._bump_epoch_and_evict_locked(geo_revoked=geo_revoked)
            return dict(self.health_map)

    def _trigger_soft_refresh_background(self) -> None:
        if self._bg_refresh_task is None or self._bg_refresh_task.done():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            self._bg_refresh_task = loop.create_task(self._safe_bg_refresh())

    async def _safe_bg_refresh(self) -> None:
        try:
            await self.refresh_probes(budget_sec=6.5)
        except Exception:
            pass

    def _ensure_active_refresh_loop(self) -> None:
        if self._active_loop_task is None or self._active_loop_task.done():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            self._active_loop_task = loop.create_task(self._active_refresh_loop())

    async def _active_refresh_loop(self) -> None:
        """Keep active long-lived tunnels re-verified; sleeps completely when idle (0 tunnels)."""
        while self.active_tunnels:
            await asyncio.sleep(ACTIVE_REFRESH_INTERVAL_SEC)
            if not self.active_tunnels:
                break
            try:
                await self.refresh_probes(budget_sec=6.5)
            except Exception:
                self._bump_epoch_and_evict_locked()

    def register_and_commit_tunnel_sync(
        self,
        dial_id: int,
        role: str,
        upstream_name: str,
        client_writer: asyncio.StreamWriter,
        upstream_writer: asyncio.StreamWriter,
        reply_bytes: bytes,
    ) -> Optional[int]:
        """Atomic non-await commit barrier: re-checks eligibility/epoch, registers tunnel, queues 200/0x00."""
        inflight = self.inflight_dials.pop(dial_id, None)
        now = time.monotonic()
        if (
            inflight is None
            or inflight.cancelled
            or (inflight.role, inflight.upstream_name) != (role, upstream_name)
            or not self.is_upstream_currently_valid(role, upstream_name, now, inflight.endpoint)
        ):
            upstream_writer.close()
            return None
        tid = self._next_id()
        endpoint = self.health_map[upstream_name].candidate.endpoint
        self.active_tunnels[tid] = ActiveTunnel(tid, role, upstream_name, client_writer, upstream_writer, endpoint)
        client_writer.write(reply_bytes)
        self._ensure_active_refresh_loop()
        return tid

    def set_policy(
        self,
        desktop_mode: Optional[str] = None,
        allow_countries: Optional[Any] = None,
        expected_instance_id: Optional[str] = None,
        expected_revision: Optional[int] = None,
        tx_id: Optional[str] = None,
        expected_tx_id: Any = _TX_ID_UNSET,
    ) -> Dict[str, Any]:
        if expected_instance_id is not None and expected_instance_id != self.instance_id:
            raise GatewayError("instance_mismatch", "Gateway restarted since preflight; please re-check")
        previous_countries = self.allow_countries
        if expected_revision is not None:
            try:
                if type(expected_revision) not in (int, str):
                    raise ValueError("Expected an integer")
                revision = int(expected_revision)
            except ValueError as exc:
                raise GatewayError("invalid_revision", "Expected revision must be an integer") from exc
            if revision != self.mode_revision:
                raise GatewayError("revision_conflict", "Gateway mode changed concurrently; please re-check")
        if expected_tx_id is not _TX_ID_UNSET and validate_tx_id(expected_tx_id) != self.tx_id:
            raise GatewayError("tx_id_conflict", "Gateway policy is owned by a different transaction; please re-check")

        mode = self.desktop_mode if desktop_mode is None else desktop_mode
        if mode not in VALID_MODES:
            raise GatewayError("invalid_mode", f"Mode must be one of {VALID_MODES}")
        countries = previous_countries if allow_countries is None else frozenset(normalize_allowed_countries(allow_countries))
        owner = validate_tx_id(tx_id)
        revision = self.mode_revision + 1
        # Publish the complete policy only after the atomic state file replacement succeeds.
        self._save_persisted_state(mode, revision, countries, owner)
        self.desktop_mode, self.mode_revision, self.allow_countries, self.tx_id = mode, revision, countries, owner
        evicted = self._bump_epoch_and_evict_locked(geo_revoked=bool(previous_countries - countries))
        return self.status_dict(evicted_tunnels=evicted)

    def mark_ws_degraded(self, upstream_name: Optional[str] = None) -> Dict[str, Any]:
        now = time.monotonic()
        targets: List[UpstreamHealth] = []
        if upstream_name and upstream_name in self.health_map:
            targets = [self.health_map[upstream_name]]
        else:
            ordered = self.ordered_eligible_upstreams("bridge", now)
            if ordered:
                targets = [ordered[0]]
        for h in targets:
            h.degraded_until = now + WS_DEGRADE_TTL_SEC
        append_gateway_error_log(self.gw_dir, "ws_degraded", {"upstreams": [h.candidate.name for h in targets]})
        self._bump_epoch_and_evict_locked()
        return self.status_dict()

    def failure_diagnosis(self, role: str) -> str:
        now = time.monotonic()
        if not self.health_map:
            return "no_upstreams_discovered"
        reasons = [h.reason for h in self.health_map.values()]
        if all(r == "probe_deadline_exceeded" for r in reasons):
            return "probe_deadline_exceeded"
        mode = "auto" if role == "bridge" else self.desktop_mode
        if mode != "auto":
            target = self.health_map.get(mode)
            if target is None:
                return f"locked_upstream_{mode}_missing"
            return f"locked_upstream_{mode}_{target.reason}"
        if any(r.startswith("geo_blocked_") for r in reasons):
            locs = sorted({h.loc for h in self.health_map.values() if h.loc})
            return f"no_eligible_sg_au_upstream(observed={','.join(locs)})"
        if self.ordered_eligible_upstreams(role, now):
            return "upstream_dial_failed"
        return "no_eligible_sg_au_upstream"

    def status_dict(self, evicted_tunnels: int = 0) -> Dict[str, Any]:
        now = time.monotonic()
        bridge_win = self.ordered_eligible_upstreams("bridge", now)
        desk_win = self.ordered_eligible_upstreams("desktop", now)
        return {
            "ok": True,
            "pid": os.getpid(),
            "uid": os.getuid(),
            "instance_id": self.instance_id,
            "started_at": self.started_at_iso,
            "script_sha256": self.code_sha256,
            "bind_host": self.bind_host,
            "desktop_port": self.actual_desktop_port,
            "bridge_port": self.actual_bridge_port,
            "desktop_mode": self.desktop_mode,
            "mode_revision": self.mode_revision,
            "tx_id": self.tx_id,
            "last_tx_id": self.tx_id,
            "allow_countries": sorted(self.allow_countries),
            "epoch": self.epoch,
            "active_tunnels": len(self.active_tunnels),
            "evicted_tunnels": evicted_tunnels,
            "selected_bridge": bridge_win[0].candidate.name if bridge_win else None,
            "selected_desktop": desk_win[0].candidate.name if desk_win else None,
            "upstreams": [h.to_public_dict(now, self.allow_countries) for h in self.health_map.values()],
        }

    async def handle_data_client(
        self, role: str, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
    ) -> None:
        try:
            first = await asyncio.wait_for(client_reader.readexactly(1), timeout=5.0)
            try:
                if first == b"\x05":
                    await self._handle_socks5(role, client_reader, client_writer)
                else:
                    await self._handle_http_connect(role, first, client_reader, client_writer)
            except (asyncio.IncompleteReadError, TimeoutError, ValueError):
                self._record_protocol_rejection(role, "malformed_request")
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError, OSError):
            pass
        finally:
            client_writer.close()
            try:
                await client_writer.wait_closed()
            except Exception:
                pass

    def _record_protocol_rejection(self, role: str, reason: str) -> None:
        append_gateway_error_log(self.gw_dir, "protocol_rejected", {"role": role, "reason": reason})

    async def _establish_and_splice(
        self,
        role: str,
        target_host: str,
        target_port: int,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        success_reply_fn: Any,
        reject_reply_bytes: bytes,
    ) -> None:
        now = time.monotonic()
        if self.needs_sync_probe(role, now):
            await self.refresh_probes(budget_sec=6.5)
            now = time.monotonic()
        elif self.needs_soft_refresh(now):
            self._trigger_soft_refresh_background()

        candidates = self.ordered_eligible_upstreams(role, now)
        if not candidates:
            client_writer.write(reject_reply_bytes)
            await client_writer.drain()
            return

        committed_tid: Optional[int] = None
        up_reader: Optional[asyncio.StreamReader] = None
        up_writer: Optional[asyncio.StreamWriter] = None

        for idx, health in enumerate(candidates):
            candidate = health.candidate
            if not self.is_upstream_currently_valid(role, candidate.name, time.monotonic(), candidate.endpoint):
                continue
            dial_id = self._next_id()
            inflight = InflightDial(
                dial_id=dial_id,
                role=role,
                upstream_name=candidate.name,
                snapshot_epoch=self.epoch,
                endpoint=candidate.endpoint,
            )
            self.inflight_dials[dial_id] = inflight
            try:
                r, w = await dial_upstream_tunnel(candidate, target_host, target_port, timeout=DIAL_TIMEOUT_SEC)
                inflight.upstream_writer = w
            except Exception:
                self.inflight_dials.pop(dial_id, None)
                health.degraded_until = time.monotonic() + WS_DEGRADE_TTL_SEC
                # Pre-commit failover allowed ONLY in auto mode before 200/0x00 is sent
                if (role == "bridge" or self.desktop_mode == "auto") and idx + 1 < len(candidates):
                    continue
                break

            committed_tid = self.register_and_commit_tunnel_sync(
                dial_id=dial_id,
                role=role,
                upstream_name=candidate.name,
                client_writer=client_writer,
                upstream_writer=w,
                reply_bytes=success_reply_fn(),
            )
            if committed_tid is not None:
                up_reader, up_writer = r, w
                break

        if committed_tid is None or up_reader is None or up_writer is None:
            client_writer.write(reject_reply_bytes)
            await client_writer.drain()
            return

        try:
            await self._bidirectional_splice(client_reader, client_writer, up_reader, up_writer)
        finally:
            self.active_tunnels.pop(committed_tid, None)
            up_writer.close()
            try:
                await up_writer.wait_closed()
            except Exception:
                pass

    async def _bidirectional_splice(
        self,
        c_reader: asyncio.StreamReader,
        c_writer: asyncio.StreamWriter,
        u_reader: asyncio.StreamReader,
        u_writer: asyncio.StreamWriter,
    ) -> None:
        async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
            while data := await src.read(65536):
                dst.write(data)
                await dst.drain()
            if dst.can_write_eof():
                dst.write_eof()

        tasks: Tuple[asyncio.Task[None], ...] = ()
        try:
            await c_writer.drain()
            tasks = (
                asyncio.create_task(_pipe(c_reader, u_writer)),
                asyncio.create_task(_pipe(u_reader, c_writer)),
            )
            await asyncio.gather(*tasks)
        except BaseException:
            _abort_streams(c_writer, u_writer)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        else:
            c_writer.close()
            u_writer.close()

    async def _handle_socks5(
        self, role: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        nmethods = (await asyncio.wait_for(reader.readexactly(1), timeout=5.0))[0]
        methods = await asyncio.wait_for(reader.readexactly(nmethods), timeout=5.0)
        if 0x00 not in methods:
            self._record_protocol_rejection(role, "socks_auth_method")
            writer.write(b"\x05\xff")
            await writer.drain()
            return
        writer.write(b"\x05\x00")
        await writer.drain()

        hdr = await asyncio.wait_for(reader.readexactly(4), timeout=5.0)
        ver, cmd, _, atyp = hdr[0], hdr[1], hdr[2], hdr[3]
        if ver != 0x05 or cmd != 0x01:
            self._record_protocol_rejection(role, "socks_command")
            writer.write(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00")
            await writer.drain()
            return
        if atyp != 0x03:
            # Reject raw IPv4/IPv6 (ATYP 0x01/0x04) including local Fake-IPs!
            self._record_protocol_rejection(role, "ip_literal_forbidden" if atyp in (0x01, 0x04) else "socks_address_type")
            writer.write(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
            await writer.drain()
            return

        dlen = (await asyncio.wait_for(reader.readexactly(1), timeout=5.0))[0]
        raw_dom = (await asyncio.wait_for(reader.readexactly(dlen), timeout=5.0)).decode("utf-8", errors="replace")
        raw_port = int.from_bytes(await asyncio.wait_for(reader.readexactly(2), timeout=5.0), "big")
        try:
            host, port = validate_target_domain_port(raw_dom, raw_port)
            if host == SELFCHECK_HOST:
                raise ProtocolRejectError("invalid_selfcheck", "Self-check requires HTTP CONNECT header")
        except ProtocolRejectError as exc:
            self._record_protocol_rejection(role, exc.code)
            writer.write(b"\x05\x02\x00\x01\x00\x00\x00\x00\x00\x00")
            await writer.drain()
            return

        await self._establish_and_splice(
            role=role,
            target_host=host,
            target_port=port,
            client_reader=reader,
            client_writer=writer,
            success_reply_fn=lambda: b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00",
            reject_reply_bytes=b"\x05\x02\x00\x01\x00\x00\x00\x00\x00\x00",
        )

    async def _handle_http_connect(
        self, role: str, first_byte: bytes, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        rest = await asyncio.wait_for(reader.readline(), timeout=5.0)
        req_line = (first_byte + rest).decode("latin1", errors="replace").strip()
        parts = req_line.split()
        if len(parts) < 2 or parts[0].upper() != "CONNECT":
            self._record_protocol_rejection(role, "http_405")
            writer.write(b"HTTP/1.1 405 Method Not Allowed\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return

        headers: Dict[str, str] = {}
        for _ in range(64):
            line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if line in (b"\r\n", b"\n", b""):
                break
            decoded = line.decode("latin1", errors="replace")
            if ":" in decoded:
                k, v = decoded.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        target = parts[1]
        if ":" not in target or target.startswith("["):
            self._record_protocol_rejection(role, "http_400")
            writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return
        raw_host, raw_port = target.rsplit(":", 1)
        try:
            host, port = validate_target_domain_port(raw_host, raw_port)
        except ProtocolRejectError as exc:
            self._record_protocol_rejection(role, exc.code)
            writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return

        if host == SELFCHECK_HOST and port == SELFCHECK_PORT:
            tok = headers.get("x-gateway-token", "")
            if self.consume_selfcheck_token(tok, role):
                resp = (
                    "HTTP/1.1 200 GatewaySelfCheckOK\r\n"
                    f"X-Gateway-Instance: {self.instance_id}\r\n"
                    f"X-Gateway-Role: {role}\r\n"
                    "Connection: close\r\nContent-Length: 0\r\n\r\n"
                )
                writer.write(resp.encode("ascii"))
            else:
                self._record_protocol_rejection(role, "invalid_selfcheck")
                writer.write(b"HTTP/1.1 403 InvalidSelfCheckToken\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return

        await self._establish_and_splice(
            role=role,
            target_host=host,
            target_port=port,
            client_reader=reader,
            client_writer=writer,
            success_reply_fn=lambda: b"HTTP/1.1 200 Connection Established\r\n\r\n",
            reject_reply_bytes=b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\nContent-Length: 0\r\n\r\n",
        )

    def _accept_control_connection(self, ctrl_server_sock: socket.socket) -> None:
        try:
            conn, _ = ctrl_server_sock.accept()
        except OSError:
            return
        asyncio.create_task(self._handle_control_socket(conn))

    async def _handle_control_socket(self, conn: socket.socket) -> None:
        loop = asyncio.get_running_loop()
        conn.setblocking(False)
        try:
            verify_unix_peer_uid(conn)
            raw = b""
            while b"\n" not in raw and len(raw) < 65536:
                chunk = await asyncio.wait_for(loop.sock_recv(conn, 4096), timeout=3.0)
                if not chunk:
                    break
                raw += chunk
            req = json.loads(raw.decode("utf-8").strip() or "{}")
            cmd = req.get("cmd")
            if cmd == "ping":
                res = self.status_dict()
                res["echo_nonce"] = str(req.get("nonce", ""))
                res["selfcheck_tokens"] = self.issue_selfcheck_tokens()
            elif cmd == "status":
                res = self.status_dict()
            elif cmd == "probe":
                budget = float(req.get("budget_sec", 4.5))
                await self.refresh_probes(budget_sec=budget)
                res = self.status_dict()
                role = str(req.get("require_ready_port") or "")
                if role in ("bridge", "desktop"):
                    ready = res[f"selected_{role}"] is not None
                    res["ready"] = ready
                    if not ready:
                        res["ok"] = False
                        res["error_code"] = self.failure_diagnosis(role)
            elif cmd == "set_mode":
                probe_budget = None
                if req.get("probe_now"):
                    try:
                        probe_budget = float(req.get("budget_sec", 4.0))
                        if not math.isfinite(probe_budget) or probe_budget <= 0:
                            raise ValueError("Expected a positive budget")
                    except (TypeError, ValueError, OverflowError) as exc:
                        raise GatewayError("invalid_probe_budget", "Probe budget must be a positive number") from exc
                res = self.set_policy(
                    desktop_mode=req.get("desktop_mode"),
                    allow_countries=req.get("allow_countries"),
                    expected_instance_id=req.get("expected_instance_id"),
                    expected_revision=req.get("expected_revision"),
                    tx_id=req.get("tx_id"),
                    expected_tx_id=req.get("expected_tx_id", _TX_ID_UNSET),
                )
                if probe_budget is not None:
                    await self.refresh_probes(budget_sec=probe_budget)
                    if res["mode_revision"] == self.mode_revision:
                        res = self.status_dict(evicted_tunnels=res["evicted_tunnels"])
                    else:
                        res["upstreams"] = []
            elif cmd == "mark_ws_degraded":
                res = self.mark_ws_degraded(req.get("upstream"))
            elif cmd == "shutdown":
                res = {"ok": True, "shutting_down": True, "instance_id": self.instance_id}
                if self._stop_event is not None:
                    self._stop_event.set()
            else:
                res = {"ok": False, "error_code": "unknown_cmd", "error": f"Unknown cmd: {cmd!r}"}
        except GatewayError as exc:
            res = {"ok": False, "error_code": exc.code, "error": exc.message}
        except Exception as exc:
            res = {"ok": False, "error_code": "internal_error", "error": str(exc)}

        try:
            payload = (json.dumps(res, ensure_ascii=False) + "\n").encode("utf-8")
            await asyncio.wait_for(loop.sock_sendall(conn, payload), timeout=2.0)
        except Exception:
            pass
        finally:
            conn.close()

    async def serve_forever(self) -> int:
        self._probe_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()

        lock_path = self.gw_dir / "gateway.lock"
        lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(lock_fd)
            raise GatewayError("already_running", "Another codex_net_gateway instance holds gateway.lock") from exc

        ctrl_path = self.gw_dir / "ctl.sock"
        runtime_path = self.gw_dir / "runtime.json"
        ctrl_sock = _bind_unix_socket_any_depth(ctrl_path)
        ctrl_sock.setblocking(False)
        loop = asyncio.get_running_loop()

        try:
            desk_srv = await asyncio.start_server(
                lambda r, w: self.handle_data_client("desktop", r, w),
                host=self.bind_host,
                port=self.req_desktop_port,
                reuse_address=True,
            )
            bridge_srv = await asyncio.start_server(
                lambda r, w: self.handle_data_client("bridge", r, w),
                host=self.bind_host,
                port=self.req_bridge_port,
                reuse_address=True,
            )
        except OSError as exc:
            ctrl_sock.close()
            try:
                ctrl_path.unlink()
            except OSError:
                pass
            os.close(lock_fd)
            raise GatewayError("port_conflict", f"Failed to bind gateway loopback ports: {exc}") from exc

        self.actual_desktop_port = int(desk_srv.sockets[0].getsockname()[1])
        self.actual_bridge_port = int(bridge_srv.sockets[0].getsockname()[1])
        loop.add_reader(ctrl_sock.fileno(), self._accept_control_connection, ctrl_sock)

        atomic_write_json(
            runtime_path,
            {
                "pid": os.getpid(),
                "uid": os.getuid(),
                "instance_id": self.instance_id,
                "script_sha256": self.code_sha256,
                "bind_host": self.bind_host,
                "desktop_port": self.actual_desktop_port,
                "bridge_port": self.actual_bridge_port,
                "started_at": self.started_at_iso,
            },
        )

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, self._stop_event.set)
            except NotImplementedError:
                pass

        try:
            await self._stop_event.wait()
        finally:
            loop.remove_reader(ctrl_sock.fileno())
            ctrl_sock.close()
            for p in (ctrl_path, runtime_path):
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass
            desk_srv.close()
            bridge_srv.close()
            for tid, tun in list(self.active_tunnels.items()):
                self.active_tunnels.pop(tid, None)
                _abort_streams(tun.client_writer, tun.upstream_writer)
            await asyncio.gather(desk_srv.wait_closed(), bridge_srv.wait_closed(), return_exceptions=True)
            self._executor.shutdown(wait=False)
            os.close(lock_fd)
        return 0


def control_rpc(gw_dir: Path, payload: Dict[str, Any], timeout: float = 3.0) -> Dict[str, Any]:
    sock_path = gw_dir / "ctl.sock"
    if not sock_path.exists():
        raise GatewayError("not_running", "Gateway control socket is not present")
    st = sock_path.lstat()
    if st.st_uid != os.getuid() or not stat.S_ISSOCK(st.st_mode):
        raise GatewayError("unsafe_control_socket", "Control socket has invalid ownership or file type")
    s: Optional[socket.socket] = None
    try:
        s = _connect_unix_socket_any_depth(sock_path, timeout=timeout)
        verify_unix_peer_uid(s)
        s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        buf = b""
        while b"\n" not in buf and len(buf) < 262144:
            chunk = s.recv(8192)
            if not chunk:
                break
            buf += chunk
        if not buf:
            raise GatewayError("control_eof", "Empty reply from gateway control socket")
        return json.loads(buf.decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise GatewayError("control_io_error", f"Control RPC failed: {exc}") from exc
    finally:
        if s is not None:
            s.close()


def _tcp_selfcheck(host: str, port: int, expected_role: str, expected_instance_id: str, token: str, timeout: float) -> None:
    if timeout <= 0.05:
        raise GatewayError("probe_deadline_exceeded", "Deadline exceeded during data-port selfcheck")
    try:
        with socket.create_connection((host, port), timeout=min(1.5, timeout)) as sock:
            sock.settimeout(min(1.5, timeout))
            authority = format_host_port(SELFCHECK_HOST, SELFCHECK_PORT)
            req = (
                f"CONNECT {authority} HTTP/1.1\r\n"
                f"Host: {authority}\r\n"
                f"X-Gateway-Token: {token}\r\n\r\n"
            )
            sock.sendall(req.encode("ascii"))
            raw = b""
            while b"\r\n\r\n" not in raw and len(raw) < 8192:
                chunk = sock.recv(2048)
                if not chunk:
                    break
                raw += chunk
    except OSError as exc:
        raise GatewayError("port_conflict", f"Data port {port} unreachable or hijacked: {exc}") from exc

    text = raw.decode("latin1", errors="replace")
    lines = text.split("\r\n")
    if not lines or "200 GatewaySelfCheckOK" not in lines[0]:
        raise GatewayError("port_conflict", f"Data port {port} is occupied by a non-gateway process")
    hdrs: Dict[str, str] = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            hdrs[k.strip().lower()] = v.strip()
    if hdrs.get("x-gateway-instance") != expected_instance_id or hdrs.get("x-gateway-role") != expected_role:
        raise GatewayError("port_conflict", f"Data port {port} failed instance/role binding verification")


def verify_live_gateway(
    gw_dir: Path, deadline_mono: float, expected_sha256: Optional[str] = None
) -> Dict[str, Any]:
    """Two-factor instance verification: UID-authenticated ctl.sock nonce + single-use TCP selfcheck on both ports."""
    rem = deadline_mono - time.monotonic()
    if rem <= 0.1:
        raise GatewayError("probe_deadline_exceeded", "Insufficient budget to verify gateway")
    nonce = secrets.token_hex(16)
    ping = control_rpc(gw_dir, {"cmd": "ping", "nonce": nonce}, timeout=min(2.0, rem))
    if not ping.get("ok") or ping.get("echo_nonce") != nonce or ping.get("uid") != os.getuid():
        raise GatewayError("identity_failed", "Gateway control ping failed nonce or UID check")
    if expected_sha256 and ping.get("script_sha256") != expected_sha256:
        raise GatewayError("version_mismatch", "Running gateway script_sha256 differs from expected release")
    normalize_allowed_countries(ping.get("allow_countries", []))

    inst_id = str(ping["instance_id"])
    b_host = str(ping["bind_host"])
    d_port = int(ping["desktop_port"])
    b_port = int(ping["bridge_port"])
    tokens = ping.get("selfcheck_tokens") or {}
    _tcp_selfcheck(b_host, d_port, "desktop", inst_id, str(tokens.get("desktop", "")), deadline_mono - time.monotonic())
    _tcp_selfcheck(b_host, b_port, "bridge", inst_id, str(tokens.get("bridge", "")), deadline_mono - time.monotonic())
    return ping


def verify_probe_identity(verified: Dict[str, Any], probed: Dict[str, Any]) -> None:
    for field, code in (("instance_id", "instance_mismatch"), ("script_sha256", "version_mismatch")):
        value = verified.get(field)
        if not isinstance(value, str) or not value or probed.get(field) != value:
            raise GatewayError(code, f"Gateway probe {field} differs from the verified gateway identity")


def spawn_detached_gateway(
    gw_dir: Path,
    bind_host: str = LOOPBACK_IPV4,
    desktop_port: int = DEFAULT_DESKTOP_PORT,
    bridge_port: int = DEFAULT_BRIDGE_PORT,
) -> int:
    cmd = [
        sys.executable,
        "-B",
        os.path.realpath(__file__),
        "serve",
        "--host",
        bind_host,
        "--desktop-port",
        str(desktop_port),
        "--bridge-port",
        str(bridge_port),
    ]
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C.UTF-8", "HOME": os.path.expanduser("~")}
    cfg_override = os.environ.get("CODEX_BLACKBOX_CONFIG_DIR", "").strip()
    if cfg_override:
        env["CODEX_BLACKBOX_CONFIG_DIR"] = cfg_override
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        start_new_session=True,
        close_fds=True,
    )
    return proc.pid


def ensure_running_and_ready(
    gw_dir: Path,
    budget_ms: int = DEFAULT_GATEWAY_PROBE_BUDGET_MS,
    require_ready_port: Optional[str] = None,
    desktop_port: int = DEFAULT_DESKTOP_PORT,
    bridge_port: int = DEFAULT_BRIDGE_PORT,
    no_autostart: bool = False,
) -> Dict[str, Any]:
    """Single monotonic-clock deadline covering gateway verification/autostart + upstream SG/AU readiness."""
    deadline = time.monotonic() + max(0.5, budget_ms / 1000.0)
    verified: Optional[Dict[str, Any]] = None
    try:
        verified = verify_live_gateway(gw_dir, deadline_mono=deadline)
    except GatewayError as exc:
        if exc.code == "port_conflict":
            raise
        if no_autostart:
            raise
        # Check if desired ports are already bound by a third-party process before spawning
        for port in (desktop_port, bridge_port):
            if port > 0:
                try:
                    with socket.create_connection((LOOPBACK_IPV4, port), timeout=0.25):
                        raise GatewayError(
                            "port_conflict", f"Loopback port {port} is already occupied by an unverified process"
                        )
                except OSError:
                    pass
        spawn_detached_gateway(gw_dir, LOOPBACK_IPV4, desktop_port, bridge_port)
        while time.monotonic() < deadline:
            try:
                verified = verify_live_gateway(gw_dir, deadline_mono=deadline)
                break
            except GatewayError as poll_exc:
                if poll_exc.code == "port_conflict":
                    raise
                time.sleep(0.08)
        if verified is None:
            raise GatewayError("probe_deadline_exceeded", "Timed out waiting for local gateway to start")

    if require_ready_port in ("bridge", "desktop"):
        rem = deadline - time.monotonic()
        if rem <= 0.2:
            raise GatewayError("probe_deadline_exceeded", "Budget exhausted before upstream probe")
        probe_res = control_rpc(
            gw_dir,
            {"cmd": "probe", "budget_sec": max(0.3, rem - 0.1), "require_ready_port": require_ready_port},
            timeout=max(0.35, rem),
        )
        verify_probe_identity(verified, probe_res)
        if not probe_res.get("ok") or not probe_res.get("ready", True):
            code = str(probe_res.get("error_code") or "no_eligible_sg_au_upstream")
            raise GatewayError(code, f"No verified SG/AU upstream ready on {require_ready_port}: {code}")
        return probe_res
    return verified


def launchd_bind_arguments(plist_path: Path) -> List[str]:
    try:
        with plist_path.open("rb") as stream:
            config = plistlib.load(stream)
    except (OSError, ValueError, ExpatError):
        return []
    argv = config.get("ProgramArguments") if isinstance(config, dict) else None
    if not isinstance(argv, list):
        return []

    options: Dict[str, str] = {}
    for arg, next_arg in zip(argv, [*argv[1:], None]):
        if not isinstance(arg, str):
            continue
        option, separator, value = arg.partition("=")
        if not separator:
            value = next_arg
        if option not in ("--host", "--desktop-port", "--bridge-port") or not isinstance(value, str):
            continue
        try:
            if option == "--host":
                options[option] = validate_bind_loopback(value)
            elif 0 <= (port := int(value)) <= 65535:
                options[option] = str(port)
        except (GatewayError, ValueError):
            continue
    return [arg for pair in options.items() for arg in pair]


def launchd_plist_path(label: str, plist_dir: Path, *, create_dir: bool = False) -> Path:
    try:
        validate_launchd_label(label)
    except ValueError as exc:
        raise GatewayError("invalid_launchd_label", str(exc)) from exc

    agents_dir = plist_dir.expanduser().absolute()
    if ".." in agents_dir.parts:
        raise GatewayError("unsafe_launchd_plist", f"LaunchAgents directory contains parent traversal: {agents_dir}")
    agents_dir = agents_dir.parent.resolve() / agents_dir.name
    try:
        if create_dir:
            agents_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
        directory_stat = agents_dir.lstat()
    except FileNotFoundError:
        if create_dir:
            raise
        return agents_dir / f"{label}.plist"
    except OSError as exc:
        raise GatewayError("unsafe_launchd_plist", f"Cannot open LaunchAgents directory: {agents_dir}") from exc
    if (not stat.S_ISDIR(directory_stat.st_mode) or directory_stat.st_uid != os.getuid()
            or directory_stat.st_mode & 0o022):
        raise GatewayError("unsafe_launchd_plist", f"LaunchAgents directory must be user-owned and protected: {agents_dir}")

    plist_path = agents_dir / f"{label}.plist"
    try:
        plist_stat = plist_path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(plist_stat.st_mode) or plist_stat.st_uid != os.getuid():
            raise GatewayError("unsafe_launchd_plist", f"Launchd plist must be a user-owned regular file: {plist_path}")
    return plist_path


def bootout_launchd_service(service_target: str, *, launchctl: str = "/bin/launchctl") -> None:
    try:
        bootout = subprocess.run([launchctl, "bootout", service_target], capture_output=True, text=True, timeout=10)
        for attempt in range(30):
            check = subprocess.run([launchctl, "print", service_target], capture_output=True, text=True, timeout=5)
            if check.returncode != 0:
                detail = check.stderr.strip()
                if bootout.returncode == 0 or any(line.startswith(("Could not find service ", "Could not find domain "))
                                                  for line in detail.splitlines()):
                    return
                raise GatewayError("launchd_bootout_failed", f"Cannot establish that {service_target} is unloaded: {detail}")
            if attempt < 29:
                time.sleep(0.1)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GatewayError("launchd_bootout_failed", f"Cannot unload {service_target}: {exc}") from exc
    raise GatewayError("launchd_bootout_failed", f"Launchd service {service_target} is still loaded after bootout")


def install_launchd_agent(
    gw_dir: Path,
    script_path: Optional[str] = None,
    label: str = LAUNCHD_LABEL,
    plist_dir: Optional[Path] = None,
    desktop_port: int = DEFAULT_DESKTOP_PORT,
    bridge_port: int = DEFAULT_BRIDGE_PORT,
    *,
    bind_host: str = LOOPBACK_IPV4,
) -> Dict[str, Any]:
    agents_dir = Path(plist_dir or (Path.home() / "Library/LaunchAgents"))
    plist_path = launchd_plist_path(label, agents_dir)
    bind_host = validate_bind_loopback(bind_host)
    target_script = os.path.abspath(os.path.expanduser(script_path or __file__))
    expected_sha = script_sha256(target_script)
    log_path = gw_dir / "launchd.log"

    env_vars: Dict[str, str] = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C.UTF-8"}
    cfg_override = os.environ.get("CODEX_BLACKBOX_CONFIG_DIR", "").strip()
    if cfg_override:
        env_vars["CODEX_BLACKBOX_CONFIG_DIR"] = os.path.realpath(os.path.expanduser(cfg_override))

    plist_obj = {
        "Label": label,
        "ProgramArguments": [
            "/usr/bin/python3",
            "-B",
            target_script,
            "serve",
            "--host",
            bind_host,
            "--desktop-port",
            str(desktop_port),
            "--bridge-port",
            str(bridge_port),
        ],
        "EnvironmentVariables": env_vars,
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(log_path),
        "StandardErrorPath": str(log_path),
    }

    domain = f"gui/{os.getuid()}"
    svc_target = f"{domain}/{label}"
    bootout_launchd_service(svc_target)

    try:
        control_rpc(gw_dir, {"cmd": "shutdown"}, timeout=1.5)
    except GatewayError:
        pass

    wait_free_deadline = time.monotonic() + 2.5
    while time.monotonic() < wait_free_deadline:
        busy = False
        for p in (desktop_port, bridge_port):
            if p > 0:
                try:
                    with socket.create_connection((bind_host, p), timeout=0.15):
                        busy = True
                except OSError:
                    pass
        if not busy:
            break
        time.sleep(0.08)

    plist_path = launchd_plist_path(label, plist_path.parent, create_dir=True)
    _atomic_write_bytes(plist_path, plistlib.dumps(plist_obj), mode=0o644)

    boot = subprocess.run(["/bin/launchctl", "bootstrap", domain, str(plist_path)], capture_output=True, text=True, timeout=10)
    if boot.returncode != 0:
        raise GatewayError("launchd_bootstrap_failed", f"launchctl bootstrap failed: {boot.stderr.strip()}")

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            info = verify_live_gateway(gw_dir, deadline_mono=deadline, expected_sha256=expected_sha)
            return {"ok": True, "label": label, "plist_path": str(plist_path), "gateway": info}
        except GatewayError:
            time.sleep(0.1)
    raise GatewayError("launchd_verify_timeout", "Gateway launchd service did not pass versioned self-check in 5s")


def uninstall_launchd_agent(
    gw_dir: Path, label: str = LAUNCHD_LABEL, plist_dir: Optional[Path] = None
) -> Dict[str, Any]:
    agents_dir = Path(plist_dir or (Path.home() / "Library/LaunchAgents"))
    plist_path = launchd_plist_path(label, agents_dir)
    domain = f"gui/{os.getuid()}"
    svc_target = f"{domain}/{label}"
    bootout_launchd_service(svc_target)

    try:
        control_rpc(gw_dir, {"cmd": "shutdown"}, timeout=1.5)
    except GatewayError:
        pass
    plist_path.unlink(missing_ok=True)
    return {"ok": True, "uninstalled": label, "plist_path": str(plist_path)}


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            f"With active tunnels, wait {ACTIVE_REFRESH_INTERVAL_SEC:g}s before each refresh. "
            f"Traffic can trigger background refresh after {SOFT_TTL_SEC:g}s since the last check. "
            f"Successful verification expires after {HARD_TTL_SEC:g}s."
        ),
    )
    subs = p.add_subparsers(dest="command", required=True)

    serve = subs.add_parser("serve", help="Run dual-port loopback smart gateway.")
    serve.add_argument("--host", default=LOOPBACK_IPV4)
    serve.add_argument("--desktop-port", type=int, default=DEFAULT_DESKTOP_PORT)
    serve.add_argument("--bridge-port", type=int, default=DEFAULT_BRIDGE_PORT)
    serve.add_argument("--allow-test-upstreams", action="store_true", help=argparse.SUPPRESS)
    serve.add_argument("--test-upstreams-json", default=None, help=argparse.SUPPRESS)
    serve.add_argument("--test-ca-bundle", default=None, help=argparse.SUPPRESS)

    subs.add_parser("status", help="Verify and print live gateway status.")

    probe = subs.add_parser(
        "probe",
        help="Check upstream exit country and unauthenticated endpoint reachability.",
        description="Check upstream exit country and unauthenticated HTTPS endpoint reachability, then report eligibility.",
    )
    probe.add_argument("--budget-ms", type=int, default=DEFAULT_GATEWAY_PROBE_BUDGET_MS)

    ens = subs.add_parser("ensure-running", help="Ensure verified gateway is running and optionally ready.")
    ens.add_argument("--budget-ms", type=int, default=DEFAULT_GATEWAY_PROBE_BUDGET_MS)
    ens.add_argument("--require-ready-port", choices=("bridge", "desktop"), default=None)
    ens.add_argument("--desktop-port", type=int, default=DEFAULT_DESKTOP_PORT)
    ens.add_argument("--bridge-port", type=int, default=DEFAULT_BRIDGE_PORT)
    ens.add_argument("--no-autostart", action="store_true")

    sm = subs.add_parser("set-mode", help="Update desktop routing mode with optional CAS checks.")
    sm.add_argument("--mode", choices=VALID_MODES, required=True)
    sm.add_argument("--allow-countries", default=None)
    sm.add_argument("--expected-instance-id", default=None)
    sm.add_argument("--expected-revision", type=int, default=None)
    sm.add_argument("--tx-id", default=None, help="Assign the updated policy to this transaction.")
    sm.add_argument("--expected-tx-id", default=argparse.SUPPRESS, help="Require the current policy owner to match.")
    sm.add_argument("--probe-now", action="store_true")

    deg = subs.add_parser("mark-ws-degraded", help="Mark an upstream temporarily degraded for WebSocket.")
    deg.add_argument("--upstream", default=None)

    subs.add_parser("shutdown", help="Gracefully stop a running gateway instance.")

    inst = subs.add_parser("install-agent", help="Install/reload macOS launchd KeepAlive agent.")
    inst.add_argument("--script-path", default=None)
    inst.add_argument("--label", default=LAUNCHD_LABEL)
    inst.add_argument("--plist-dir", default=None)
    inst.add_argument("--host", default=LOOPBACK_IPV4)
    inst.add_argument("--desktop-port", type=int, default=DEFAULT_DESKTOP_PORT)
    inst.add_argument("--bridge-port", type=int, default=DEFAULT_BRIDGE_PORT)

    uninst = subs.add_parser("uninstall-agent", help="Remove macOS launchd agent.")
    uninst.add_argument("--label", default=LAUNCHD_LABEL)
    uninst.add_argument("--plist-dir", default=None)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        gw_dir = resolve_gateway_dir()
        if args.command == "serve":
            engine = GatewayEngine(
                gw_dir=gw_dir,
                bind_host=args.host,
                desktop_port=args.desktop_port,
                bridge_port=args.bridge_port,
                allow_test_upstreams=args.allow_test_upstreams,
                test_upstreams_spec=args.test_upstreams_json,
                test_ca_bundle=args.test_ca_bundle,
            )
            return asyncio.run(engine.serve_forever())

        if args.command == "status":
            res = verify_live_gateway(gw_dir, deadline_mono=time.monotonic() + 3.0)
        elif args.command == "probe":
            ens = ensure_running_and_ready(gw_dir, budget_ms=args.budget_ms)
            rem = max(0.5, args.budget_ms / 1000.0)
            res = control_rpc(gw_dir, {"cmd": "probe", "budget_sec": rem}, timeout=rem + 0.5)
            verify_probe_identity(ens, res)
        elif args.command == "ensure-running":
            res = ensure_running_and_ready(
                gw_dir,
                budget_ms=args.budget_ms,
                require_ready_port=args.require_ready_port,
                desktop_port=args.desktop_port,
                bridge_port=args.bridge_port,
                no_autostart=args.no_autostart,
            )
        elif args.command == "set-mode":
            verify_live_gateway(gw_dir, deadline_mono=time.monotonic() + 2.5)
            res = control_rpc(
                gw_dir,
                {
                    "cmd": "set_mode",
                    "desktop_mode": args.mode,
                    "allow_countries": args.allow_countries,
                    "expected_instance_id": args.expected_instance_id,
                    "expected_revision": args.expected_revision,
                    "tx_id": args.tx_id,
                    **({"expected_tx_id": args.expected_tx_id} if hasattr(args, "expected_tx_id") else {}),
                    "probe_now": bool(args.probe_now),
                },
                timeout=5.0,
            )
            if not res.get("ok"):
                raise GatewayError(str(res.get("error_code", "set_mode_failed")), str(res.get("error", "Failed")))
        elif args.command == "mark-ws-degraded":
            res = control_rpc(gw_dir, {"cmd": "mark_ws_degraded", "upstream": args.upstream}, timeout=2.0)
        elif args.command == "shutdown":
            res = control_rpc(gw_dir, {"cmd": "shutdown"}, timeout=2.0)
        elif args.command == "install-agent":
            res = install_launchd_agent(
                gw_dir,
                script_path=args.script_path,
                label=args.label,
                plist_dir=Path(args.plist_dir) if args.plist_dir else None,
                desktop_port=args.desktop_port,
                bridge_port=args.bridge_port,
                bind_host=args.host,
            )
        elif args.command == "uninstall-agent":
            res = uninstall_launchd_agent(
                gw_dir,
                label=args.label,
                plist_dir=Path(args.plist_dir) if args.plist_dir else None,
            )
        else:
            raise GatewayError("unknown_command", f"Unsupported command {args.command}")

        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok", True) else 1
    except GatewayError as exc:
        print(json.dumps({"ok": False, "error_code": exc.code, "error": exc.message}, ensure_ascii=False), file=sys.stderr)
        return 75 if exc.code in ("no_eligible_sg_au_upstream", "probe_deadline_exceeded") or exc.code.startswith(("no_eligible_", "locked_upstream_")) else 1


if __name__ == "__main__":
    sys.exit(main())
