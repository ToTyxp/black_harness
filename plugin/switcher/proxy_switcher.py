#!/usr/bin/python3
"""User-scoped Codex smart gateway switcher (SG/AU Geo-Fence + Zero-Restart Mode Switch).

Python 3.9+ standard library only. Canonical source tracked in codex-blackbox mother repo.
"""

from __future__ import annotations

import argparse
import base64
import dataclasses
import datetime
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import re
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

KEYS: Tuple[str, ...] = (
    "HTTP_PROXY",
    "http_proxy",
    "HTTPS_PROXY",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)
UI_PROFILES: Tuple[str, ...] = ("gateway_auto", "gateway_xingyun", "gateway_clash")
PROFILES: Tuple[str, ...] = UI_PROFILES + ("gateway_system",)
PROFILE_TO_MODE: Dict[str, str] = {
    "gateway_auto": "auto",
    "gateway_xingyun": "xingyun",
    "gateway_clash": "clash",
    "gateway_system": "system",
}
NAMES: Dict[str, str] = {
    "gateway_auto": "智能网关 · 自动优选（仅新/澳）",
    "gateway_xingyun": "智能网关 · 锁定星云（仅新/澳）",
    "gateway_clash": "智能网关 · 锁定 Clash（仅新/澳）",
    "gateway_system": "智能网关 · 锁定系统代理（仅新/澳）",
}
MARKER = "# Codex Proxy Switcher (managed smart gateway variables)"
ASSIGN = re.compile(r"^[ \t]*(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*=[ \t]*")
LOCKED_LOOPBACK_BYPASS = ",".join(("localhost", "127.0.0.1", "::1"))
CAS_REJECTIONS = frozenset((
    "instance_mismatch", "revision_conflict", "tx_id_conflict", "tx_mismatch", "invalid_mode", "invalid_tx_id",
))


class SwitchError(Exception):
    pass


class IdentityError(SwitchError):
    pass


class AtomicWriteError(OSError):
    def __init__(self, committed: bool) -> None:
        super().__init__("atomic write failed")
        self.committed = committed


def load_gateway_module(home: Optional[Path] = None) -> Any:
    override = os.environ.get("CODEX_NET_GATEWAY_PY", "").strip()
    candidates: List[Path] = []
    if override:
        candidates.append(Path(os.path.expanduser(override)))
    here = Path(__file__).resolve()
    candidates.append(here.parent.parent / "scripts" / "codex_net_gateway.py")
    user_home = Path(home or Path.home())
    candidates.append(user_home / ".gemini/config/plugins/codex-blackbox/scripts/codex_net_gateway.py")

    for cand in candidates:
        if cand.is_file():
            spec = importlib.util.spec_from_file_location("codex_net_gateway", str(cand))
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                sys.modules["codex_net_gateway"] = mod
                spec.loader.exec_module(mod)
                return mod
    raise SwitchError("找不到 codex_net_gateway.py 模块；请先发布启用 codex-blackbox 插件快照。")


def run(argv: Sequence[Any], env: Optional[Dict[str, str]] = None, timeout: int = 20) -> str:
    """Never include captured process output in errors: it may contain secrets."""
    try:
        result = subprocess.run(
            [str(x) for x in argv],
            env=env,
            timeout=timeout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired as exc:
        raise SwitchError("操作超时：" + Path(str(argv[0])).name) from exc
    except OSError as exc:
        raise SwitchError("无法运行：" + Path(str(argv[0])).name) from exc
    if result.returncode:
        raise SwitchError(f"操作失败：{Path(str(argv[0])).name}（退出码 {result.returncode}）")
    return result.stdout


def clean_env(values: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    result = {k: v for k, v in os.environ.items() if k not in KEYS}
    if values is not None:
        result.update({k: values[k] for k in KEYS if k in values})
    return result


@dataclasses.dataclass(frozen=True)
class EnvRecord:
    raw: str
    key: Optional[str] = None
    value: Optional[str] = None


def env_records(data: bytes) -> List[EnvRecord]:
    text = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    if "\x00" in text:
        raise SwitchError(".env 含无效字符；未改动配置。")
    records: List[EnvRecord] = []
    start = 0
    while start < len(text):
        line_end = text.find("\n", start)
        line_end = len(text) if line_end < 0 else line_end + 1
        line = text[start:line_end]
        match = ASSIGN.match(line)
        if not match:
            stripped = line.strip()
            if (
                stripped
                and not stripped.startswith("#")
                and not re.fullmatch(r"(?:export[ \t]+)?[A-Za-z_][A-Za-z0-9_]*", stripped)
            ):
                raise SwitchError(".env 含不支持的记录；请先检查赋值格式。")
            records.append(EnvRecord(line))
            start = line_end
            continue
        value_start = start + match.end()
        position = value_start
        quote: Optional[str] = None
        escaped = False
        value_end: Optional[int] = None
        while position < len(text):
            char = text[position]
            if escaped:
                if char == "\n":
                    raise SwitchError(".env 不支持反斜线跨行；请先检查赋值格式。")
                escaped = False
            elif char == "\\" and quote != "'":
                escaped = True
            elif quote:
                if char == quote:
                    quote = None
            elif char in ("'", '"'):
                quote = char
            elif char == "#" and (position == value_start or text[position - 1] in " \t"):
                value_end = position
                position = text.find("\n", position)
                position = len(text) if position < 0 else position
                break
            elif char == "\n":
                break
            position += 1
        if quote or escaped:
            raise SwitchError(".env 引号或转义未闭合；未改动配置。")
        if value_end is None:
            value_end = position
        end = position + 1 if position < len(text) else position
        records.append(EnvRecord(text[start:end], match.group(1), text[value_start:value_end].strip()))
        start = end
    return records


def env_entries(data: bytes) -> Dict[str, List[str]]:
    entries: Dict[str, List[str]] = {k: [] for k in KEYS}
    for record in env_records(data):
        if record.key in entries and record.value is not None:
            value = record.value
            if value[:1] in ("'", '"'):
                if len(value) < 2 or value[-1] != value[0] or value[0] in value[1:-1]:
                    raise SwitchError(".env 中的代理变量格式不支持；请先检查引号。")
                value = value[1:-1]
            elif "'" in value or '"' in value:
                raise SwitchError(".env 中的代理变量格式不支持；请先检查引号。")
            if any(c in value for c in "\r\n\x00"):
                raise SwitchError(".env 代理变量含无效字符。")
            entries[record.key].append(value)
    return entries


def gateway_proxy_values(bind_host: str, desktop_port: int) -> Dict[str, str]:
    """Force all 8 proxy keys with fixed loopback NO_PROXY (never inherit wildcard/external bypasses)."""
    authority = f"[{bind_host}]" if ":" in bind_host else bind_host
    http_url = f"http://{authority}:{int(desktop_port)}"
    socks_url = f"socks5h://{authority}:{int(desktop_port)}"
    return {
        "HTTP_PROXY": http_url,
        "http_proxy": http_url,
        "HTTPS_PROXY": http_url,
        "https_proxy": http_url,
        "ALL_PROXY": socks_url,
        "all_proxy": socks_url,
        "NO_PROXY": LOCKED_LOOPBACK_BYPASS,
        "no_proxy": LOCKED_LOOPBACK_BYPASS,
    }


def serialize_env(original: bytes, values: Dict[str, str]) -> bytes:
    records = env_records(original)
    for key in KEYS:
        value = values.get(key, "")
        if any(c in value for c in "\r\n\x00'\"\\$"):
            raise SwitchError("代理值含不支持的字符，未改动配置。")
    present = {record.key for record in records if record.key in KEYS}
    blocks = [MARKER + "\n"]
    blocks += [key + "=" + values.get(key, "") + "\n" for key in KEYS if key not in present]
    for record in records:
        if record.key in KEYS:
            blocks.append(record.key + "=" + values.get(record.key, "") + "\n")
        elif not record.raw.rstrip("\n").startswith("# Codex Proxy Switcher"):
            blocks.append(record.raw)
    result = "".join(blocks)
    if not result.endswith("\n"):
        result += "\n"
    return result.encode("utf-8")


def bytes_sha256(data: Optional[bytes]) -> str:
    if data is None:
        return "MISSING"
    return hashlib.sha256(data).hexdigest()


def private_directory(path: Path) -> None:
    if path.is_symlink():
        raise SwitchError("安全目录不能是符号链接。")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.stat().st_uid != os.getuid():
        raise SwitchError("安全目录不属于当前用户。")
    path.chmod(0o700)


def read_original(path: Path) -> Tuple[Optional[bytes], Optional[int]]:
    if path.is_symlink():
        raise SwitchError(".env 是符号链接；为避免改写其他位置，已停止。")
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise SwitchError(".env 不是当前用户拥有的普通文件。")
        return path.read_bytes(), stat.S_IMODE(info.st_mode)
    except FileNotFoundError:
        return None, None


def atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    committed = False
    temp: Optional[str] = None
    try:
        fd, temp = tempfile.mkstemp(prefix=".proxy-switcher-", dir=str(path.parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                os.fchmod(handle.fileno(), mode)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, str(path))
            committed = True
            directory = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if temp and os.path.exists(temp):
                os.unlink(temp)
    except Exception as error:
        raise AtomicWriteError(committed) from error


def backup_original(directory: Path, original: Optional[bytes]) -> str:
    private_directory(directory)
    name = datetime.datetime.now().strftime("env-%Y%m%d-%H%M%S-")
    fd, path = tempfile.mkstemp(
        prefix=name, suffix=".backup" if original is not None else ".was-missing", dir=str(directory)
    )
    with os.fdopen(fd, "wb") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(original if original is not None else b"Original .env did not exist.\n")
        handle.flush()
        os.fsync(handle.fileno())
    return path


@dataclasses.dataclass(frozen=True)
class Process:
    pid: int
    parent: int
    start: str
    executable: str


def processes() -> List[Process]:
    result: List[Process] = []
    for line in run(["/bin/ps", "-axo", "pid=,ppid=,lstart=,comm="]).splitlines():
        fields = line.strip().split(None, 7)
        if len(fields) == 8 and fields[0].isdigit() and fields[1].isdigit():
            executable = str(Path(fields[7]).resolve()) if fields[7].startswith("/") else fields[7]
            result.append(Process(int(fields[0]), int(fields[1]), " ".join(fields[2:7]), executable))
    return result


def native_binary(path: Path | str) -> str:
    resolved = Path(path).resolve()
    if not resolved.is_file():
        raise SwitchError("找不到 Codex CLI。")
    with resolved.open("rb") as handle:
        prefix = handle.read(2048)
    if prefix.startswith(b"#!"):
        candidate = resolved.parent.parent / "CodexCLI.app/Contents/MacOS/codex"
        if b"../CodexCLI.app/Contents/MacOS/codex" not in prefix or not candidate.is_file():
            raise SwitchError("无法识别 Codex CLI 启动器；未猜测运行目标。")
        resolved = candidate.resolve()
    return str(resolved)


def process_proxy_env(pid: int) -> Dict[str, str]:
    raw = run(["/bin/ps", "eww", "-p", str(pid), "-o", "command="])
    result: Dict[str, str] = {}
    fields = list(re.finditer(r"(?:^|\s)([A-Za-z_][A-Za-z0-9_]*)=", raw))
    for index, match in enumerate(fields):
        if match.group(1) in KEYS:
            end = fields[index + 1].start() if index + 1 < len(fields) else len(raw)
            result[match.group(1)] = raw[match.end() : end].rstrip()
    return result


def proxy_key_summary(observed: Any, expected: Dict[str, str]) -> Dict[str, List[str]]:
    obs = observed if isinstance(observed, dict) else {}
    return {
        "present": [key for key in KEYS if key in obs],
        "missing": [key for key in KEYS if key not in obs],
        "matching": [key for key in KEYS if key in obs and obs[key] == expected[key]],
        "different": [key for key in KEYS if key in obs and obs[key] != expected[key]],
    }


def process_role(pid: int) -> str:
    raw = run(["/bin/ps", "-p", str(pid), "-o", "args="]).strip()
    roles = re.findall(r"(?:^|\s)(app-server|exec-server)(?=\s|$)", raw)
    if len(roles) > 1:
        raise IdentityError("Codex 子进程角色参数不明确。")
    return roles[0] if roles else "other"


class MacRuntime:
    def __init__(self, home: Optional[Path] = None) -> None:
        self.home = Path(home or Path.home())
        self.app: Optional[Path] = None
        self.desktop_exe = ""
        for path in (
            Path("/Applications/ChatGPT.app"),
            Path("/Applications/Codex.app"),
            self.home / "Applications/ChatGPT.app",
            self.home / "Applications/Codex.app",
        ):
            try:
                with (path / "Contents/Info.plist").open("rb") as handle:
                    info = plistlib.load(handle)
                if info.get("CFBundleIdentifier") == "com.openai.codex":
                    executable = path / "Contents/MacOS" / info["CFBundleExecutable"]
                    if executable.is_file():
                        self.app, self.desktop_exe = path, str(executable.resolve())
                        break
            except (OSError, ValueError, KeyError):
                pass
        if self.app is None:
            raise SwitchError("找不到已安装的 com.openai.codex 桌面应用。")
        standalone = self.home / ".local/bin/codex"
        self.cli = (
            str(standalone)
            if standalone.is_file()
            else str(self.app / "Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex")
        )
        self.standalone_native = native_binary(self.cli)
        self.desktop_native = native_binary(self.app / "Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex")
        self.replacement_observations: Dict[str, Any] = {}
        self.env_loader_observations: List[Dict[str, Any]] = []

    def daemon_version(self) -> Dict[str, Any]:
        try:
            return json.loads(run([self.cli, "app-server", "daemon", "version"], timeout=12))
        except (ValueError, TypeError) as exc:
            raise SwitchError("无法读取 Codex 共享服务状态。") from exc

    def daemon_process(self, rows: List[Process], daemon_native: str) -> Optional[Process]:
        pid_path = self.home / ".codex/app-server-daemon/daemon.pid"
        try:
            metadata = json.loads(pid_path.read_text(encoding="utf-8"))
            pid, start = metadata["pid"], metadata["processStartTime"]
            if type(pid) is not int or pid <= 0 or not isinstance(start, str):
                return None
        except (OSError, ValueError, TypeError, KeyError):
            return None
        norm_start = " ".join(start.split())
        return next((p for p in rows if p.pid == pid and p.start == norm_start and p.executable == daemon_native), None)

    def snapshot(self) -> Dict[str, Any]:
        version = self.daemon_version()
        rows = processes()
        desktop = [p for p in rows if p.executable == self.desktop_exe]
        if len(desktop) > 1:
            raise IdentityError("检测到多个 Codex 桌面主进程，已停止。")
        managed = version.get("managedCodexPath")
        if not managed:
            raise SwitchError("共享服务未报告可验证的 managedCodexPath。")
        daemon_native = native_binary(managed)
        daemon = self.daemon_process(rows, daemon_native)
        if version.get("status") == "running" and daemon is None:
            raise SwitchError("共享服务尚未出现可验证的进程。")
        inherited: Dict[str, Dict[str, str]] = {}
        observation_status: Dict[str, str] = {}
        for kind, found in (("desktop", desktop[0] if desktop else None), ("daemon", daemon)):
            try:
                inherited[kind + "_env"] = process_proxy_env(found.pid) if found else {}
                observation_status[kind] = "observed" if found else "not_observed"
            except SwitchError:
                inherited[kind + "_env"] = {}
                observation_status[kind] = "unavailable"
        return {
            "desktop": desktop[0] if desktop else None,
            "daemon": daemon,
            **inherited,
            "startup_observation_status": observation_status,
            "daemon_native": daemon_native,
            "daemon_status": version.get("status"),
        }

    def quit_desktop(self, before: Dict[str, Any]) -> None:
        if not before["desktop"]:
            return
        run(["/usr/bin/osascript", "-e", 'tell application id "com.openai.codex" to quit'], timeout=20)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if not any(p.executable == self.desktop_exe for p in processes()):
                return
            time.sleep(0.4)
        raise SwitchError("Codex 未在 20 秒内正常退出；未改动配置。请处理未保存工作后重试。")

    def restart_daemon(self, values: Dict[str, str]) -> None:
        run([self.cli, "app-server", "daemon", "restart"], env=clean_env(values), timeout=40)

    def launch_desktop(self, values: Dict[str, str]) -> None:
        argv = ["/usr/bin/open", "-a", str(self.app)]
        for key in KEYS:
            if key in values:
                argv += ["--env", key + "=" + values[key]]
        run(argv, env=clean_env(values), timeout=15)

    def verify_replacements(self, before: Dict[str, Any], values: Dict[str, str]) -> Dict[str, Any]:
        self.replacement_observations = {}
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            try:
                now = self.snapshot()
                self.replacement_observations = {
                    kind: {"pid": now[kind].pid, "start": now[kind].start} if now[kind] else None
                    for kind in ("desktop", "daemon")
                }
                self.replacement_observations["daemon_status"] = now["daemon_status"]
                desktop_ok = now["desktop"] and (not before["desktop"] or now["desktop"].pid != before["desktop"].pid)
                daemon_ok = (
                    now["daemon"]
                    and now["daemon_status"] == "running"
                    and (not before["daemon"] or now["daemon"].pid != before["daemon"].pid)
                )
                if desktop_ok and daemon_ok:
                    observations: Dict[str, Any] = {}
                    for kind in ("desktop", "daemon"):
                        observations[kind] = proxy_key_summary(now[kind + "_env"], values)
                        observations[kind]["status"] = now.get("startup_observation_status", {}).get(kind, "observed")
                    child_status = "not_observed"
                    children = [
                        p
                        for p in processes()
                        if p.parent == now["desktop"].pid
                        and p.executable == self.desktop_native
                        and process_role(p.pid) == "app-server"
                    ]
                    if len(children) > 1:
                        raise IdentityError("新桌面存在多个本地 app-server 子进程，身份不明确。")
                    if children:
                        try:
                            observations["desktop_stdio_child"] = proxy_key_summary(
                                process_proxy_env(children[0].pid), values
                            )
                            observations["desktop_stdio_child"]["status"] = "observed"
                        except SwitchError:
                            observations["desktop_stdio_child"] = {"status": "unavailable"}
                        child_status = "role_and_identity_verified"
                    return {
                        "desktop_pid": now["desktop"].pid,
                        "desktop_start": now["desktop"].start,
                        "daemon_pid": now["daemon"].pid,
                        "daemon_start": now["daemon"].start,
                        "daemon_native": now["daemon_native"],
                        "process_replacements": "verified",
                        "desktop_stdio_child": child_status,
                        "desktop_stdio_child_pid": children[0].pid if children else None,
                        "startup_env_observations": observations,
                    }
            except IdentityError:
                raise
            except SwitchError:
                pass
            time.sleep(0.5)
        raise SwitchError("桌面或共享服务未完成可验证的进程替换。")

    def verify_env_loaders(self, values: Dict[str, str], env_path: Path, daemon_native: str) -> List[str]:
        verified: List[str] = []
        self.env_loader_observations = []
        code = (
            'import os,json;print("PROXY_SWITCHER_PROBE="+json.dumps({k:os.environ.get(k) for k in '
            + repr(KEYS)
            + "}))"
        )
        for binary in dict.fromkeys((self.desktop_native, self.standalone_native, daemon_native)):
            with tempfile.TemporaryDirectory(prefix="codex-proxy-probe-") as folder:
                root = Path(folder)
                root.chmod(0o700)
                codex_home = root / "codex"
                codex_home.mkdir(mode=0o700)
                (codex_home / ".env").symlink_to(env_path)
                (codex_home / "config.toml").write_text('cli_auth_credentials_store="file"\n', encoding="utf-8")
                env = {
                    "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                    "LANG": "en_US.UTF-8",
                    "HOME": str(root),
                    "CODEX_HOME": str(codex_home),
                    "TMPDIR": str(root),
                }
                env.update({k: "switcher-inherited-conflict" for k in KEYS})
                out = run(
                    [
                        binary,
                        "--no-daemon",
                        "sandbox",
                        "-c",
                        'sandbox_mode="read-only"',
                        "-c",
                        'shell_environment_policy.inherit="all"',
                        "/usr/bin/python3",
                        "-c",
                        code,
                    ],
                    env=env,
                    timeout=20,
                )
                lines = [line for line in out.splitlines() if line.startswith("PROXY_SWITCHER_PROBE=")]
                if len(lines) != 1:
                    raise SwitchError("Codex .env 加载验证未返回有效结果。")
                try:
                    loaded = json.loads(lines[0].split("=", 1)[1])
                except ValueError as exc:
                    raise SwitchError("Codex .env 加载验证结果无效。") from exc
                self.env_loader_observations.append(dict(binary=binary, **proxy_key_summary(loaded, values)))
                if loaded != values:
                    raise SwitchError("Codex 二进制未正确加载全部八个代理变量。")
                verified.append(binary)
        return verified

    def recover(self, before: Dict[str, Any], restore_daemon: bool = True) -> List[str]:
        problems: List[str] = []
        if restore_daemon:
            try:
                if before.get("daemon"):
                    self.restart_daemon(before.get("daemon_env") or {})
                else:
                    run([self.cli, "app-server", "daemon", "stop"], timeout=30)
            except SwitchError as error:
                problems.append("共享服务恢复失败：" + str(error))
        try:
            current_desk = next((p for p in processes() if p.executable == self.desktop_exe), None)
            current_identity = {"pid": current_desk.pid, "start": current_desk.start} if current_desk else None
            if current_identity != before["desktop"]:
                self.quit_desktop({"desktop": current_desk})
                if before.get("desktop"):
                    self.launch_desktop(before.get("desktop_env") or {})
        except SwitchError as error:
            problems.append("桌面恢复失败：" + str(error))
        return problems


def is_already_bound_to_gateway(
    env_bytes: Optional[bytes], snap: Dict[str, Any], expected_values: Dict[str, str]
) -> bool:
    if env_bytes is None:
        return False
    try:
        entries = env_entries(env_bytes)
    except SwitchError:
        return False
    for k, exp in expected_values.items():
        vals = entries.get(k) or []
        if not vals or vals[-1] != exp:
            return False
    # If daemon is running, its startup env must already match expected_values
    if snap.get("daemon"):
        d_env = snap.get("daemon_env") or {}
        if any(d_env.get(k) != expected_values[k] for k in KEYS):
            return False
    # If desktop is running and env was observable, verify it is not pointing elsewhere
    if snap.get("desktop") and snap.get("startup_observation_status", {}).get("desktop") == "observed":
        desk_env = snap.get("desktop_env") or {}
        if desk_env and any(desk_env.get(k) != expected_values[k] for k in KEYS if k in desk_env):
            return False
    return True


def pending_tx_path(home: Path) -> Path:
    return home / ".codex/proxy-switcher-backups/pending-tx.json"


def write_pending_tx(home: Path, tx: Dict[str, Any]) -> Path:
    p = pending_tx_path(home)
    private_directory(p.parent)
    atomic_write(p, (json.dumps(tx, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return p


@contextmanager
def switcher_lock(home: Path) -> Iterator[None]:
    codex_home = home / ".codex"
    if codex_home.is_symlink() or not codex_home.is_dir() or codex_home.stat().st_uid != os.getuid():
        raise SwitchError("找不到安全的 ~/.codex 目录。")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(codex_home / "proxy-switcher.lock"), flags, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SwitchError("另一个代理切换正在进行。") from exc
        yield
    finally:
        os.close(fd)


def gateway_tx_status(info: Dict[str, Any]) -> None:
    if (
        not isinstance(info, dict)
        or info.get("ok") is not True
        or not isinstance(info.get("instance_id"), str)
        or not info.get("instance_id")
        or type(info.get("mode_revision")) is not int
        or info["mode_revision"] < 1
        or "last_tx_id" not in info
        or (info["last_tx_id"] is not None and not isinstance(info["last_tx_id"], str))
    ):
        raise SwitchError("无法确认网关事务所有权，请检查网关版本及运行状态。")


def rollback_gateway(mod: Any, gw_dir: Optional[Path], tx: Dict[str, Any]) -> bool:
    if tx.get("prev_desktop_mode") not in mod.VALID_MODES:
        raise SwitchError("预写日志中的原网关策略无效。")
    try:
        current = mod.control_rpc(gw_dir, {"cmd": "status"}, timeout=2.0)
    except mod.GatewayError as exc:
        if exc.code != "not_running":
            raise
        current = mod.ensure_running_and_ready(gw_dir)
    gateway_tx_status(current)
    if current["last_tx_id"] != tx["tx_id"]:
        return False
    # The owner survives a gateway restart. CAS against the instance and revision we just read.
    rollback_id = uuid.uuid4().hex
    restored = mod.control_rpc(
        gw_dir,
        {
            "cmd": "set_mode",
            "desktop_mode": tx["prev_desktop_mode"],
            "expected_instance_id": current["instance_id"],
            "expected_revision": current["mode_revision"],
            "expected_tx_id": tx["tx_id"],
            "tx_id": rollback_id,
        },
        timeout=2.0,
    )
    gateway_tx_status(restored)
    if restored["last_tx_id"] != rollback_id or restored.get("desktop_mode") != tx["prev_desktop_mode"]:
        raise SwitchError("无法确认网关原策略已恢复。")
    return True


def rollback_env(home: Path, tx: Dict[str, Any]) -> str:
    env_path = home / ".codex/.env"
    current, mode = read_original(env_path)
    current_sha = bytes_sha256(current)
    original_sha = tx.get("original_env_sha256")
    if current_sha == original_sha and mode == tx.get("original_mode"):
        return "unchanged"
    may_have_written = tx["version"] == 1 or tx.get("bind_stage") in ("write", "restart_daemon")
    if not may_have_written or current_sha != tx["expected_updated_env_sha256"]:
        return "unchanged" if original_sha is None else "external_change"
    if tx["original_existed"]:
        backup = Path(tx["backup_path"])
        if backup.parent != pending_tx_path(home).parent:
            raise SwitchError("原 .env 备份路径不安全。")
        original, _ = read_original(backup)
        if original is None or (original_sha is not None and bytes_sha256(original) != original_sha):
            raise SwitchError("原 .env 备份缺失或已改动。")
        original_mode = tx.get("original_mode")
        atomic_write(env_path, original, original_mode if original_mode is not None else 0o600)
    else:
        env_path.unlink(missing_ok=True)
    return "restored"


def runtime_before_bind(before: Dict[str, Any]) -> Dict[str, Any]:
    saved: Dict[str, Any] = {}
    for kind in ("desktop", "daemon"):
        process = before.get(kind)
        saved[kind] = {"pid": process.pid, "start": process.start} if process is not None else None
        saved[kind + "_env"] = {k: v for k, v in (before.get(kind + "_env") or {}).items() if k in KEYS}
    return saved


@dataclasses.dataclass
class RollbackResult:
    configuration_status: str = "unchanged"
    notes: List[str] = dataclasses.field(default_factory=list)
    problems: List[str] = dataclasses.field(default_factory=list)


def rollback_transaction(
    home: Path, tx: Dict[str, Any], mod: Any, gw_dir: Optional[Path], runtime: Optional[Any],
) -> RollbackResult:
    result = RollbackResult()
    if tx["version"] == 1:
        result.notes.append("旧版事务没有网关所有权标识，已保留当前网关策略。")
    else:
        try:
            if rollback_gateway(mod, gw_dir, tx):
                result.notes.append(f"已恢复中断前的网关策略：{tx['prev_desktop_mode']}")
        except Exception:
            result.problems.append("网关原策略恢复待确认。")

    if tx["requires_restart"]:
        try:
            result.configuration_status = rollback_env(home, tx)
            if result.configuration_status == "restored":
                result.notes.append("已从预写日志恢复中断前的 .env 配置。")
            elif result.configuration_status == "external_change":
                result.notes.append(".env 已被其他程序修改；已保留外部改动。")
        except Exception:
            result.configuration_status = "restore_failed"
            result.problems.append("原 .env 恢复未完成。")

    bind_stage = tx.get("bind_stage")
    if bind_stage and not tx.get("runtime_restored") and result.configuration_status != "restore_failed":
        try:
            rt = runtime or MacRuntime(home)
            runtime_problems = rt.recover(tx["before"], restore_daemon=bind_stage == "restart_daemon")
            if runtime_problems:
                result.problems.extend(runtime_problems)
            else:
                result.notes.append("已恢复绑定前的桌面和共享服务运行状态。")
                write_pending_tx(home, {**tx, "runtime_restored": True})
        except Exception:
            result.problems.append("绑定前的进程状态恢复未完成。")

    if not result.problems:
        p = pending_tx_path(home)
        try:
            os.replace(p, p.parent / f"recovered-tx-{uuid.uuid4().hex}.json")
        except OSError:
            result.problems.append("无法归档已恢复的切换事务。")
    return result


def _recover_pending_tx_locked(
    home: Path, gw_mod: Optional[Any], gw_dir: Optional[Path], runtime: Optional[Any],
) -> List[str]:
    p = pending_tx_path(home)
    try:
        if p.parent.is_symlink():
            raise SwitchError("预写日志目录不安全。")
        data, _ = read_original(p)
        if data is None:
            return []
        tx = json.loads(data)
        if (
            not isinstance(tx, dict)
            or tx.get("version") not in (1, 2)
            or type(tx.get("requires_restart")) is not bool
            or (tx["version"] == 2 and (not isinstance(tx.get("tx_id"), str) or not tx["tx_id"]))
        ):
            raise ValueError()
    except (OSError, ValueError) as exc:
        raise SwitchError("无法读取未完成的切换事务，已保留预写日志。") from exc

    mod = None
    if tx["version"] == 2:
        mod = gw_mod or load_gateway_module(home)
        if gw_dir is None:
            gw_dir = mod.resolve_gateway_dir()
    recovery = rollback_transaction(home, tx, mod, gw_dir, runtime)
    if recovery.problems:
        raise SwitchError("未完成的切换事务仍待恢复：" + "；".join(recovery.problems))
    return recovery.notes


def recover_pending_tx_if_any(
    home: Path, gw_mod: Optional[Any] = None, gw_dir: Optional[Path] = None, runtime: Optional[Any] = None,
) -> List[str]:
    codex_home = home / ".codex"
    if not codex_home.exists() and not codex_home.is_symlink():
        return []
    with switcher_lock(home):
        return _recover_pending_tx_locked(home, gw_mod, gw_dir, runtime)


def safe_proxy_value(value: str) -> str:
    if not value:
        return ""
    try:
        parts = urlsplit(value)
        if parts.scheme in ("http", "https", "socks5", "socks5h") and parts.hostname and parts.port:
            host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
            return f"{parts.scheme}://{host}:{parts.port}" + (" [credentials hidden]" if parts.username else "")
    except ValueError:
        pass
    return "[configured; value hidden]"


def probe_verified_gateway(mod: Any, gw_dir: Path, verified: Dict[str, Any], budget_sec: float) -> Dict[str, Any]:
    try:
        probed = mod.control_rpc(gw_dir, {"cmd": "probe", "budget_sec": budget_sec}, timeout=budget_sec + 1.0)
    except mod.GatewayError as exc:
        raise SwitchError(f"本机智能网关不可用（{exc.code}）：{exc.message}") from exc
    if not isinstance(probed, dict) or probed.get("ok") is not True:
        raise SwitchError("网关上游探测失败。")
    check_gateway_identity(verified, probed)
    return probed


def check_gateway_identity(verified: Dict[str, Any], observed: Dict[str, Any]) -> None:
    for key in ("instance_id", "script_sha256"):
        if not verified.get(key) or observed.get(key) != verified[key]:
            raise IdentityError("网关在身份验证和上游探测之间发生变化，请重新检查。")


def ensure_verified_gateway_status(
    home: Path, gw_mod: Any, probe_now: bool = True, budget_ms: Optional[int] = None
) -> Tuple[Path, Dict[str, Any]]:
    if budget_ms is None:
        budget_ms = getattr(gw_mod, "DEFAULT_GATEWAY_PROBE_BUDGET_MS", 5000)
    gw_dir = gw_mod.resolve_gateway_dir()
    try:
        info = gw_mod.ensure_running_and_ready(gw_dir, budget_ms=budget_ms)
    except gw_mod.GatewayError as exc:
        raise SwitchError(f"本机智能网关不可用（{exc.code}）：{exc.message}") from exc
    if probe_now:
        info = probe_verified_gateway(gw_mod, gw_dir, info, max(1.0, budget_ms / 1000.0))
    return gw_dir, info


def format_upstream_line(u: Dict[str, Any]) -> str:
    label = str(u.get("label") or u.get("name") or "未知")
    ep = str(u.get("endpoint") or "")
    loc = str(u.get("loc") or "")
    colo = str(u.get("colo") or "")
    ms = u.get("latency_ms")
    if u.get("eligible"):
        loc_tag = f"{loc}" + (f"·{colo}" if colo else "")
        ms_tag = f"{int(round(ms))}ms" if isinstance(ms, (int, float)) else "已连通"
        return f"✓ {label} ({ep}) · 出口 {loc_tag} · {ms_tag}"
    reason = str(u.get("reason") or "不可用")
    if reason.startswith("geo_blocked_loc_"):
        return f"⛔ {label} ({ep}) · 当前出口 {loc} 非新/澳已拦截"
    if reason == "proxy_port_unreachable":
        return f"✗ {label} ({ep}) · 端口未开启"
    return f"✗ {label} ({ep}) · 不可用 ({reason})"


def check_profile(
    profile_name: str,
    home: Optional[Path] = None,
    runtime: Optional[Any] = None,
    gw_mod: Optional[Any] = None,
) -> Dict[str, Any]:
    if profile_name not in PROFILES:
        raise SwitchError("未知代理配置。")
    user_home = Path(home or Path.home())
    mod = gw_mod or load_gateway_module(user_home)
    recover_pending_tx_if_any(user_home, gw_mod=mod, runtime=runtime)
    _, gw_status = ensure_verified_gateway_status(user_home, mod, probe_now=True, budget_ms=8000)

    target_mode = PROFILE_TO_MODE[profile_name]
    upstreams: List[Dict[str, Any]] = list(gw_status.get("upstreams") or [])
    eligible = [u for u in upstreams if u.get("eligible")]
    if target_mode == "auto":
        if not eligible:
            details = "；".join(format_upstream_line(u) for u in upstreams) or "未发现可用本地代理"
            raise SwitchError(f"当前无符合新/澳（SG/AU）要求的可用通道：{details}")
        chosen = eligible[0]
    else:
        matched = [u for u in eligible if u.get("name") == target_mode]
        if not matched:
            cur = next((u for u in upstreams if u.get("name") == target_mode), None)
            detail = format_upstream_line(cur) if cur else f"未检测到 {target_mode} 配置"
            raise SwitchError(f"无法锁定该通道（需满足新/澳出口且 WebSocket 可达）：{detail}")
        chosen = matched[0]

    rt = runtime or MacRuntime(user_home)
    rt_snap = rt.snapshot()
    env_bytes, _ = read_original(user_home / ".codex/.env")
    bind_host = str(gw_status["bind_host"])
    desktop_port = int(gw_status["desktop_port"])
    expected_vals = gateway_proxy_values(bind_host, desktop_port)
    already_bound = is_already_bound_to_gateway(env_bytes, rt_snap, expected_vals)

    return {
        "profile": profile_name,
        "name": NAMES[profile_name],
        "desktop_mode": target_mode,
        "requires_restart": not already_bound,
        "env_sha256": bytes_sha256(env_bytes),
        "gateway_instance_id": str(gw_status["instance_id"]),
        "gateway_script_sha256": str(gw_status["script_sha256"]),
        "bind_host": bind_host,
        "desktop_port": desktop_port,
        "mode_revision": int(gw_status["mode_revision"]),
        "prev_desktop_mode": str(gw_status["desktop_mode"]),
        "desktop_pid": rt_snap["desktop"].pid if rt_snap.get("desktop") else None,
        "desktop_start": rt_snap["desktop"].start if rt_snap.get("desktop") else None,
        "daemon_pid": rt_snap["daemon"].pid if rt_snap.get("daemon") else None,
        "daemon_start": rt_snap["daemon"].start if rt_snap.get("daemon") else None,
        "chosen_upstream": chosen,
        "upstreams": upstreams,
        "expected_values": expected_vals,
    }


SNAPSHOT_KEYS: Tuple[str, ...] = (
    "profile",
    "desktop_mode",
    "requires_restart",
    "env_sha256",
    "gateway_instance_id",
    "gateway_script_sha256",
    "bind_host",
    "desktop_port",
    "mode_revision",
    "prev_desktop_mode",
    "desktop_pid",
    "desktop_start",
    "daemon_pid",
    "daemon_start",
)


def snapshot_of(checked: Dict[str, Any]) -> Dict[str, Any]:
    return {k: checked[k] for k in SNAPSHOT_KEYS}


def encode_snapshot(checked: Dict[str, Any]) -> str:
    payload = {"version": 2, "created": int(time.time()), "selected": snapshot_of(checked)}
    return base64.urlsafe_b64encode(json.dumps(payload, sort_keys=True).encode("utf-8")).decode("ascii")


def decode_snapshot(token: str, profile_name: str) -> Dict[str, Any]:
    try:
        value = json.loads(base64.b64decode(token.encode("ascii"), altchars=b"-_", validate=True))
        if value.get("version") != 2 or value["selected"]["profile"] != profile_name:
            raise ValueError()
        if not 0 <= time.time() - value["created"] <= 600:
            raise SwitchError("预检已超过 10 分钟，请重新选择并确认。")
        for k in SNAPSHOT_KEYS:
            if k not in value["selected"]:
                raise ValueError()
        return value["selected"]
    except SwitchError:
        raise
    except (ValueError, KeyError, TypeError) as exc:
        raise SwitchError("缺少有效的预检快照，请从切换器重新操作。") from exc


def diagnostics_path(home: Optional[Path] = None) -> Path:
    return Path(home or Path.home()) / ".codex/proxy-switcher-backups/last-result.json"


def save_diagnostics(record: Dict[str, Any], home: Path) -> Dict[str, str]:
    path = diagnostics_path(home)
    try:
        codex_home = path.parent.parent
        if codex_home.is_symlink() or not codex_home.is_dir() or codex_home.stat().st_uid != os.getuid():
            raise SwitchError("找不到安全的 ~/.codex 目录。")
        private_directory(path.parent)
        atomic_write(path, (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        return {"diagnostics_path": str(path)}
    except Exception:
        return {"diagnostics_warning": "无法确认私密诊断记录已保存。"}


def read_diagnostics(home: Optional[Path] = None) -> Dict[str, Any]:
    path = diagnostics_path(home)
    if not path.exists():
        return {"available": False}
    if path.parent.is_symlink() or path.is_symlink():
        raise SwitchError("诊断记录路径不安全。")
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict) or record.get("version") not in (1, 2):
            raise ValueError()
        return record
    except (ValueError, UnicodeError) as exc:
        raise SwitchError("诊断记录格式无效。") from exc


def apply_profile(
    profile_name: str,
    token: str,
    confirmation: str,
    home: Optional[Path] = None,
    runtime: Optional[Any] = None,
    gw_mod: Optional[Any] = None,
) -> Dict[str, Any]:
    if confirmation != "ui-v1":
        raise SwitchError("需要在界面明确确认后执行；未改动配置。")
    user_home = Path(home or Path.home())
    record: Dict[str, Any] = {
        "version": 2,
        "attempt_time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "selected_profile": profile_name if profile_name in PROFILES else "unknown",
        "last_stage": "preflight",
        "success_stage": None,
        "configuration_status": "unchanged",
    }
    try:
        result = _apply_profile(profile_name, token, user_home, runtime, gw_mod, record)
    except Exception as error:
        result = {
            "ok": False,
            "profile": profile_name,
            "error": str(error) if isinstance(error, SwitchError) else "无法读取或更新所需文件；未完成切换。",
            "configuration_status": "unchanged",
            "configuration_restored": True,
            "runtime_recovery_requested": False,
            "recovery_problems": [],
            "backup": None,
        }
        record.update(
            ok=False,
            error=result["error"],
            error_kind="IdentityError" if isinstance(error, IdentityError) else "SwitchError",
        )
        result.update(save_diagnostics(record, user_home))
        if not isinstance(error, (SwitchError, OSError, UnicodeError)):
            error = SwitchError("切换发生内部错误。")
        error.switcher_result = result  # type: ignore[attr-defined]
        raise error
    record.update(
        ok=result["ok"],
        configuration_status=result.get("configuration_status", "applied"),
        backup_path=result.get("backup"),
        hot_switched=result.get("hot_switched", False),
    )
    result.update(save_diagnostics(record, user_home))
    return result


def set_transaction_mode(
    home: Path, mod: Any, gw_dir: Path, live: Dict[str, Any], tx_id: str, target_mode: str,
) -> None:
    try:
        response = mod.control_rpc(
            gw_dir,
            {
                "cmd": "set_mode",
                "desktop_mode": target_mode,
                "expected_instance_id": live["instance_id"],
                "expected_revision": live["mode_revision"],
                "tx_id": tx_id,
            },
            timeout=3.0,
        )
    except Exception as exc:
        raise SwitchError("网关未确认切换结果，已保留预写日志以便恢复。") from exc

    if isinstance(response, dict) and response.get("ok") is False and response.get("error_code") in CAS_REJECTIONS:
        pending_tx_path(home).unlink()
        raise SwitchError("网关拒绝切换，请重新检查并确认。")

    try:
        check_transaction_owner(live, response, tx_id, target_mode)
    except SwitchError as exc:
        raise SwitchError("网关未确认切换结果，已保留预写日志以便恢复。") from exc


def check_transaction_owner(
    live: Dict[str, Any], status: Dict[str, Any], tx_id: str, target_mode: str,
) -> None:
    gateway_tx_status(status)
    check_gateway_identity(live, status)
    if status["last_tx_id"] != tx_id or status.get("desktop_mode") != target_mode:
        raise SwitchError("网关策略已被其他操作更改，请重新检查。")


def bind_desktop(
    home: Path, rt: Any, before: Dict[str, Any], tx: Dict[str, Any], updated: bytes,
    values: Dict[str, str], record: Dict[str, Any],
) -> Dict[str, Any]:
    env_path = home / ".codex/.env"

    record["last_stage"] = "quit"
    check_bind_env(env_path, tx)
    write_pending_tx(home, {**tx, "bind_stage": "quit"})
    tx["bind_stage"] = "quit"
    rt.quit_desktop(before)
    check_bind_env(env_path, tx)
    record["success_stage"] = "quit"

    record["last_stage"] = "write"
    write_pending_tx(home, {**tx, "bind_stage": "write"})
    tx["bind_stage"] = "write"
    atomic_write(env_path, updated)
    record["success_stage"] = "write"

    record["last_stage"] = "restart_daemon"
    write_pending_tx(home, {**tx, "bind_stage": "restart_daemon"})
    tx["bind_stage"] = "restart_daemon"
    rt.restart_daemon(values)
    record["success_stage"] = "restart_daemon"

    record["last_stage"] = "launch_desktop"
    rt.launch_desktop(values)
    record["success_stage"] = "launch_desktop"

    record["last_stage"] = "verify_replacements"
    verification = rt.verify_replacements(before, values)
    record["processes"] = verification
    record["success_stage"] = "verify_replacements"

    record["last_stage"] = "verify_env_loaders"
    loaders = rt.verify_env_loaders(values, env_path, verification["daemon_native"])
    record["env_loader_binaries"] = loaders
    record["success_stage"] = "verify_env_loaders"
    return {
        "values": values,
        "processes": verification,
        "env_loader_binaries": loaders,
    }


def check_bind_env(env_path: Path, tx: Dict[str, Any]) -> None:
    current, mode = read_original(env_path)
    if bytes_sha256(current) != tx["original_env_sha256"] or mode != tx["original_mode"]:
        raise SwitchError(".env 在预检后被其他程序修改，已停止。")


def failed_bind(
    profile_name: str, error: Exception, tx: Dict[str, Any], recovery: RollbackResult,
) -> Dict[str, Any]:
    status = recovery.configuration_status
    return {
        "ok": False,
        "profile": profile_name,
        "error": str(error) if isinstance(error, SwitchError) else "切换发生内部错误。",
        "configuration_status": status,
        "configuration_restored": status in ("unchanged", "restored"),
        "runtime_recovery_requested": bool(tx.get("bind_stage")),
        "recovery_problems": recovery.problems,
        "backup": tx["backup_path"],
    }


def _apply_profile(
    profile_name: str,
    token: str,
    home: Path,
    runtime: Optional[Any],
    gw_mod: Optional[Any],
    record: Dict[str, Any],
) -> Dict[str, Any]:
    expected = decode_snapshot(token, profile_name)
    with switcher_lock(home):
        mod = gw_mod or load_gateway_module(home)
        gw_dir = mod.resolve_gateway_dir()
        _recover_pending_tx_locked(home, mod, gw_dir, runtime)
        try:
            live = mod.verify_live_gateway(
                gw_dir,
                deadline_mono=time.monotonic() + 3.0,
                expected_sha256=str(expected["gateway_script_sha256"]),
            )
        except mod.GatewayError as exc:
            raise SwitchError(f"网关实例在预检后发生变化或端口异常（{exc.code}），请重新检查确认。") from exc
        gateway_tx_status(live)

        rt = runtime or MacRuntime(home)
        original, original_mode = read_original(home / ".codex/.env")
        before = rt.snapshot()
        saved_runtime = runtime_before_bind(before)
        values = gateway_proxy_values(str(live["bind_host"]), int(live["desktop_port"]))
        now_bound = is_already_bound_to_gateway(original, before, values)

        if (
            live["instance_id"] != expected["gateway_instance_id"]
            or live["script_sha256"] != expected["gateway_script_sha256"]
            or live["mode_revision"] != expected["mode_revision"]
            or live["bind_host"] != expected["bind_host"]
            or live["desktop_port"] != expected["desktop_port"]
            or bytes_sha256(original) != expected["env_sha256"]
            or any(
                saved_runtime[kind] != (
                    {"pid": expected[kind + "_pid"], "start": expected[kind + "_start"]}
                    if expected[kind + "_pid"] is not None else None
                )
                for kind in ("desktop", "daemon")
            )
        ):
            raise SwitchError("运行状态或网关版本在确认前已变化；未执行任何改动，请重新检查并确认。")

        requires_restart = expected["requires_restart"]
        if not requires_restart and not now_bound:
            raise SwitchError("当前配置已不再处于免重启绑定态；为避免未经确认关闭桌面，已取消执行，请重新操作。")

        target_mode = PROFILE_TO_MODE[profile_name]
        tx_id = uuid.uuid4().hex
        tx = {
            "version": 2,
            "tx_id": tx_id,
            "requires_restart": requires_restart,
            "prev_desktop_mode": live["desktop_mode"],
        }
        updated = b""
        if requires_restart:
            updated = serialize_env(original or b"", values)
            tx.update(
                original_existed=original is not None,
                original_mode=original_mode,
                original_env_sha256=bytes_sha256(original),
                backup_path=backup_original(pending_tx_path(home).parent, original),
                expected_updated_env_sha256=bytes_sha256(updated),
                before=saved_runtime,
            )
        write_pending_tx(home, tx)

        record["last_stage"] = "set_gateway_mode" if requires_restart else "hot_set_mode"
        try:
            set_transaction_mode(home, mod, gw_dir, live, tx_id, target_mode)
        except SwitchError as error:
            if requires_restart:
                return failed_bind(profile_name, error, tx, RollbackResult())
            raise
        if requires_restart:
            record["success_stage"] = "set_gateway_mode"

        try:
            probed = probe_verified_gateway(mod, gw_dir, live, budget_sec=4.0)
            check_transaction_owner(live, probed, tx_id, target_mode)
            selected = probed.get("selected_desktop")
            if not selected or (target_mode != "auto" and selected != target_mode):
                raise SwitchError("所选通道在切换时失去新/澳合规连通性。")

            details = {}
            if requires_restart:
                details = bind_desktop(home, rt, before, tx, updated, values, record)
                current = mod.control_rpc(gw_dir, {"cmd": "status"}, timeout=2.0)
                check_transaction_owner(live, current, tx_id, target_mode)

            pending_tx_path(home).unlink()
        except Exception as error:
            recovery = rollback_transaction(home, tx, mod, gw_dir, rt)
            if requires_restart:
                return failed_bind(profile_name, error, tx, recovery)
            message = str(error) if isinstance(error, SwitchError) else "切换发生内部错误。"
            if recovery.problems:
                message += "；" + "；".join(recovery.problems)
            raise SwitchError(message) from error

        if not requires_restart:
            record["success_stage"] = "hot_set_mode"
        return {
            "ok": True,
            "profile": profile_name,
            "desktop_mode": target_mode,
            "hot_switched": not requires_restart,
            "backup": tx.get("backup_path"),
            "configuration_status": "applied" if requires_restart else "hot_switched",
            "gateway_port": live["desktop_port"],
            **details,
        }


def inspect_profiles(home: Optional[Path] = None, gw_mod: Optional[Any] = None) -> Dict[str, Any]:
    user_home = Path(home or Path.home())
    mod = gw_mod or load_gateway_module(user_home)
    recovery_notes = recover_pending_tx_if_any(user_home, gw_mod=mod)
    _, gw_status = ensure_verified_gateway_status(user_home, mod, probe_now=True, budget_ms=8000)

    data, _ = read_original(user_home / ".codex/.env")
    current: Dict[str, str] = {}
    if data is not None:
        for key, vals in env_entries(data).items():
            if vals:
                current[key] = (
                    safe_proxy_value(vals[-1])
                    if "PROXY" in key.upper() and "NO_PROXY" != key.upper()
                    else "[configured bypass list]"
                )

    upstreams = gw_status.get("upstreams") or []
    return {
        "gateway": {
            "bind_host": gw_status["bind_host"],
            "desktop_port": gw_status["desktop_port"],
            "bridge_port": gw_status["bridge_port"],
            "desktop_mode": gw_status["desktop_mode"],
            "mode_revision": gw_status["mode_revision"],
            "allow_countries": gw_status["allow_countries"],
        },
        "upstreams": upstreams,
        "current_proxy": current,
        "env_exists": data is not None,
        "recovery_notes": recovery_notes,
        "default_profile": UI_PROFILES[0],
    }


def ui_list_lines(home: Optional[Path] = None, gw_mod: Optional[Any] = None) -> List[str]:
    info = inspect_profiles(home=home, gw_mod=gw_mod)
    cur_mode = info["gateway"]["desktop_mode"]
    up_map = {u["name"]: u for u in info["upstreams"]}
    eligible = [u for u in info["upstreams"] if u.get("eligible")]

    lines: List[str] = []
    for idx, prof in enumerate(UI_PROFILES, 1):
        mode = PROFILE_TO_MODE[prof]
        active_mark = "【当前】" if cur_mode == mode else ""
        if mode == "auto":
            if eligible:
                best = eligible[0]
                summary = f"可用 → {best['label']} {best.get('loc','')} {int(round(best['latency_ms']))}ms"
            else:
                summary = "当前无新/澳可用通道"
        else:
            u = up_map.get(mode)
            if u and u.get("eligible"):
                summary = f"出口 {u.get('loc','')} · {int(round(u['latency_ms']))}ms"
            elif u and str(u.get("reason", "")).startswith("geo_blocked_loc_"):
                summary = f"非新/澳 ({u.get('loc','?')}) 已拦截"
            else:
                summary = "当前不可用"
        lines.append(f"{idx}. {NAMES[prof]} {active_mark}· {summary}")
    return lines


def profile_text(checked: Dict[str, Any]) -> str:
    chosen = checked["chosen_upstream"]
    lines = [
        f"目标模式：{checked['name']}",
        f"网关入口：{checked['bind_host']}:{checked['desktop_port']}（仅限新加坡 SG / 澳洲 AU 出口）",
        f"当前命中：{chosen['label']} · 出口 {chosen.get('loc','')} ({chosen.get('colo','')}) · {int(round(chosen['latency_ms']))}ms",
        "",
        "通道实测明细（同域 TLS + 地域围栏 + WebSocket 握手）：",
    ]
    for u in checked["upstreams"]:
        lines.append("  " + format_upstream_line(u))
    lines.append("")
    if checked["requires_restart"]:
        lines.append("首次绑定智能网关：确认后将安全退出并重开一次 Codex 桌面及共享服务，写入固定回环网关与 NO_PROXY。")
        lines.append("完成本次绑定后，后续切换通道将永久免重启即时生效（不影响 Antigravity 与系统全局代理）。")
    else:
        lines.append("当前已处于智能网关绑定态：确认后将在 0.1 秒内即时热切网关策略，无需退出或重启 Codex 桌面！")
    return "\n".join(lines)


def show_result(result: Dict[str, Any]) -> None:
    if result.get("ok"):
        if result.get("hot_switched"):
            message = (
                f"已即时切换至：{NAMES[result['profile']]}。\n"
                "无需重启 Codex 桌面或共享服务，新策略已生效（旧非合规连接已自动清理）。"
            )
        else:
            message = (
                f"已完成智能网关首次绑定并切换至：{NAMES[result['profile']]}。\n"
                "桌面/共享服务进程替换及 .env 加载验证均已通过；此后再次切换将免重启即时生效。\n"
                f"备份：{result.get('backup')}"
            )
    else:
        message = "切换未完成：" + str(result.get("error", "未知错误"))
        status = result.get("configuration_status", "unchanged")
        message += {
            "unchanged": "\n原配置未改动。",
            "restored": "\n原配置已完整恢复。",
            "external_change": "\n检测到外部改动，已保留外部改动。",
            "restore_failed": "\n原 .env 未完整恢复，请检查备份。",
        }.get(status, "")
        if result.get("recovery_problems"):
            message += "\n" + "\n".join(result["recovery_problems"])
    script = 'on run argv\ndisplay dialog (item 1 of argv) with title "Codex Proxy Switcher" buttons {"好"} default button "好"\nend run'
    try:
        run(["/usr/bin/osascript", "-e", script, message], timeout=300)
    except SwitchError:
        pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)

    insp = subs.add_parser("inspect", help="Inspect gateway & SG/AU upstream status; no config writes.")
    insp.add_argument("--ui", action="store_true", help=argparse.SUPPRESS)

    subs.add_parser("diagnostics", help="Read last redacted apply diagnostics.")

    chk = subs.add_parser("check", help="Check selected gateway profile and mint transaction snapshot.")
    chk.add_argument("--profile", choices=PROFILES, required=True)
    chk.add_argument("--ui", action="store_true", help=argparse.SUPPRESS)

    for command in ("apply", "dispatch"):
        ap = subs.add_parser(command)
        ap.add_argument("--profile", choices=PROFILES, required=True)
        ap.add_argument("--snapshot", required=True)
        ap.add_argument("--confirmed", required=True, choices=("ui-v1",))
        ap.add_argument("--notify", action="store_true", help=argparse.SUPPRESS)

    args = parser.parse_args(argv)
    try:
        if args.command == "inspect":
            if args.ui:
                for line in ui_list_lines():
                    print(line)
                return 0
            result: Dict[str, Any] = inspect_profiles()
        elif args.command == "diagnostics":
            result = read_diagnostics()
        elif args.command == "check":
            checked = check_profile(args.profile)
            snap_tok = encode_snapshot(checked)
            if args.ui:
                btn_label = "绑定并重启" if checked["requires_restart"] else "即时切换"
                print(snap_tok)
                print(btn_label)
                print(profile_text(checked))
                return 0
            result = {"ok": True, "profile": checked, "snapshot": snap_tok}
        elif args.command == "dispatch":
            decode_snapshot(args.snapshot, args.profile)
            command = [
                "/usr/bin/python3",
                str(Path(__file__).resolve()),
                "apply",
                "--profile",
                args.profile,
                "--snapshot",
                args.snapshot,
                "--confirmed",
                args.confirmed,
                "--notify",
            ]
            child = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
            result = {"worker_pid": child.pid, "started": True}
        else:
            result = apply_profile(args.profile, args.snapshot, args.confirmed)
            if args.notify:
                show_result(result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if args.command == "diagnostics" or result.get("ok", True) else 1
    except (SwitchError, OSError, UnicodeError) as error:
        message = str(error) if isinstance(error, SwitchError) else "无法读取或更新所需文件；未完成切换。"
        result = getattr(
            error,
            "switcher_result",
            {
                "ok": False,
                "error": message,
                "configuration_status": "unchanged",
                "configuration_restored": True,
                "runtime_recovery_requested": False,
                "recovery_problems": [],
            },
        )
        if getattr(args, "notify", False):
            show_result(result)
        if getattr(args, "ui", False):
            print(message, file=sys.stderr)
        else:
            print(json.dumps(result, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
