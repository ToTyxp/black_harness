"""Private filesystem and child environment for the capture rehearsal."""

from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import uuid

from . import runtime_contract  # noqa: F401 - exposes the plugin directory to capture entry points
from guards.defaults import DEFAULT_SOL_MODEL


SCRIPTS = Path(__file__).resolve().parents[1]
WRAPPER = SCRIPTS / "capture-codex-wrapper"
FAKE_CODEX = Path(__file__).with_name("fake_codex.py")
TEMP_ROOTS = tuple(Path(path) for path in ("/tmp", "/private/tmp", "/var/folders", "/private/var/folders"))


def _stat_or_missing(path):
    try:
        return path.stat()
    except FileNotFoundError:
        return None


def _raise_walk_error(error):
    raise error


def _logs_fingerprint(home):
    root = (home / ".gemini-codex-runs" / "logs").resolve()
    if _stat_or_missing(root) is None:
        return "ABSENT"
    brain_prefix = str((home / ".gemini" / "antigravity" / "brain").resolve()) + os.sep
    result = hashlib.sha256()
    for directory, subdirs, files in os.walk(root, onerror=_raise_walk_error):
        subdirs.sort()
        for name in sorted(files):
            path = Path(directory) / name
            rel = path.relative_to(root)
            if rel.parts[0] == "events" and path.suffix == ".jsonl" and path.is_file():
                included_identity = False
                with path.open("rb") as stream:
                    for line in stream:
                        try:
                            local = json.loads(line).get("local_only") or {}
                            transcript = os.path.realpath(str(local.get("transcript_path") or ""))
                        except (AttributeError, ValueError, OSError):
                            transcript = ""
                        if transcript.startswith(brain_prefix):
                            continue
                        if not included_identity:
                            result.update(f"EVENTS:{rel}\n".encode())
                            included_identity = True
                        result.update(line)
            else:
                metadata = path.lstat()
                result.update(f"{rel}:{metadata.st_size}:{metadata.st_mtime_ns}\n".encode())
    return result.hexdigest()


def fingerprint_host(home):
    """Return the two fingerprints without including host contents in evidence."""
    logs = _logs_fingerprint(home)
    try:
        with (home / ".codex" / ".env").open("rb") as stream:
            codex_env = hashlib.file_digest(stream, "sha256").hexdigest()
    except FileNotFoundError:
        codex_env = "ABSENT"
    return logs, codex_env


def pollution_evidence(before, after):
    logs_clean = before[0] == after[0]
    codex_env_clean = before[1] == after[1]
    return {"logs_before": before[0], "logs_after": after[0], "codex_env_before": before[1],
            "codex_env_after": after[1], "logs_clean": logs_clean, "codex_env_clean": codex_env_clean,
            "clean": logs_clean and codex_env_clean}


def require_private_location(path):
    path = path.resolve()
    if any(path.is_relative_to(root) for root in TEMP_ROOTS):
        raise ValueError(f"Rehearsal sandbox is in a system temporary directory: {path}")
    for directory in (path, *path.parents):
        git_marker = directory / ".git"
        bare = (directory / "HEAD").is_file() and (directory / "objects").is_dir()
        if git_marker.exists() or git_marker.is_symlink() or bare:
            raise ValueError(f"Rehearsal sandbox is inside a Git repository: {directory}")


def private_bytes(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(data)


def private_json(path, data):
    private_bytes(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())


def read_capture_frames(path):
    with path.open("rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_SH)
        return [json.loads(line) for line in stream]


def find_real_codex():
    found = shutil.which("codex")
    if found is None:
        raise FileNotFoundError("未找到真实 Codex CLI，请指定 --codex-bin")
    return found


def _live_executable(explicit):
    candidate = shutil.which(explicit) if explicit else find_real_codex()
    if not candidate:
        raise FileNotFoundError("--codex-bin 必须指向可执行的 Codex CLI")
    target = Path(candidate).resolve(strict=True)
    if target in {WRAPPER.resolve(), FAKE_CODEX.resolve()}:
        raise ValueError("实机模式需要独立的 Codex CLI")
    return str(target)


def _copy_source_file(original, target):
    try:
        fd = os.open(original, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"Codex source entry must be a regular file: {original.name}")
        private_bytes(target, stream.read())


def configure_codex(env, *, source, config, host_home, live_codex, codex_bin, scenario):
    env.pop("BBX_FAKE_SCENARIO", None)
    env.update(CODEX_BIN=str(WRAPPER), CODEX_HOME=str(source))
    if live_codex:
        env["BBX_CAPTURE_TARGET_CODEX"] = _live_executable(codex_bin)
        for name in ("auth.json", "version.json", "models_cache.json"):
            _copy_source_file(host_home / ".codex" / name, source / name)
        return
    env.update(BBX_CAPTURE_TARGET_CODEX=str(FAKE_CODEX), BBX_FAKE_SCENARIO=str(scenario))
    private_json(source / "models_cache.json", {"models": [{
        "slug": DEFAULT_SOL_MODEL, "input_modalities": ["text", "image"],
        "include_skills_usage_instructions": True, "include_plugin_usage_instructions": True,
        "include_apps_usage_instructions": True,
    }]})
    for name in ("skills", "memories"):
        path = config / "codex-home" / name
        path.mkdir(mode=0o700, parents=True)
        private_bytes(path / "fixture.md", b"Rehearsal fixture\n")


def _make_bundle(path, host_home, sandbox):
    prohibited = (host_home / ".gemini-codex-runs" / "logs", host_home / ".codex",
                  host_home / ".config" / "codex-blackbox", host_home / ".gemini" / "antigravity",
                  host_home / ".ssh", host_home / ".aws", sandbox)
    if any(path.is_relative_to(root.resolve()) for root in prohibited):
        raise ValueError("产物目录必须位于宿主凭证、宿主日志和临时沙箱之外")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if any(path.iterdir()):
        raise ValueError("产物目录必须为空")
    path.chmod(0o700)
    for name in ("artifacts", "events"):
        (path / name).mkdir(mode=0o700)


@dataclass(frozen=True)
class Sandbox:
    root: Path
    bundle: Path
    run_id: str

    @classmethod
    def create(cls, host_home, out_dir):
        runs = host_home / ".gemini-codex-runs"
        if runs.is_symlink():
            raise ValueError("宿主演练根目录不能是软链接")
        require_private_location(runs)
        runs.mkdir(mode=0o700, exist_ok=True)
        root = Path(tempfile.mkdtemp(prefix=f".capture-rehearsal-{os.getpid()}-", dir=runs))
        run_id = "rehearsal-" + uuid.uuid4().hex[:12]
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        default = runs / "capture-bundles" / f"rehearsal-{stamp}-{run_id.split('-', 1)[1]}"
        requested = Path(out_dir).expanduser().absolute() if out_dir is not None else default
        try:
            if requested.is_symlink():
                raise ValueError("产物目录不能是软链接")
            bundle = requested.resolve()
            _make_bundle(bundle, host_home, root)
            for name in ("home", "cfg", "src", "logs", "scratch"):
                (root / name).mkdir(mode=0o700)
        except BaseException:
            shutil.rmtree(root)
            raise
        return cls(root, bundle, run_id)

    def environment(self):
        env = {key: value for key, value in os.environ.items()
               if key in {"PATH", "LANG", "LC_ALL", "LC_CTYPE"}}
        env.update(HOME=str(self.root / "home"), TMPDIR=str(self.root / "scratch"),
                   TMPDIR_HOST=str(self.root / "scratch"), CODEX_BLACKBOX_CONFIG_DIR=str(self.root / "cfg"),
                   CODEX_BLACKBOX_LOG_DIR=str(self.root / "logs"), GIT_CONFIG_NOSYSTEM="1",
                   PYTHONDONTWRITEBYTECODE="1", BBX_CAPTURE_LOG=str(self.bundle / "capture.jsonl"),
                   BBX_CAPTURE_RUN_ID=self.run_id)
        return env

    def remove(self):
        for directory, subdirs, files in os.walk(self.root, onerror=_raise_walk_error):
            for path in (Path(directory), *(Path(directory) / name for name in (*subdirs, *files))):
                if not path.is_symlink():
                    path.chmod(path.stat().st_mode | stat.S_IWUSR)
        shutil.rmtree(self.root)
