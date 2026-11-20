#!/usr/bin/env python3
"""Build the isolated Codex environment shared by the pool and exec fallback."""

import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from bbx_schema import get_config_dir

CACHE_MAX_AGE = 6 * 60 * 60
REFRESH_RETRY_SEC = 15 * 60
ENABLED = ("fast_mode", "ultrafast_mode", "skip_host_skill_discovery", "omit_skill_descriptions")
DISABLED = (
    "view_image", "image_generation", "unified_image_budget", "plugins", "remote_plugin",
    "apps", "browser_use", "computer_use", "in_app_browser", "in_app_voice", "code_mode",
    "sleep_tool", "system_proxy_fallback", "unbounded_connection_retries",
)
PROFILE_WORKER = "bbx_isolated"
PROFILE_READER = "bbx_readonly"


def __getattr__(name):
    if name == "clean_gateway_proxy_env":
        from codex_net_gateway import clean_gateway_proxy_env

        return clean_gateway_proxy_env
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return [*globals(), "clean_gateway_proxy_env"]


def read_json(path, default=None):
    try:
        with path.open(encoding="utf-8") as stream:
            return json.load(stream)
    except (OSError, ValueError):
        return default


def write_private(path, content):
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def write_json(path, data):
    write_private(path, (json.dumps(data, ensure_ascii=False) + "\n").encode())


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise OSError("Invalid private pool directory")
    path.chmod(0o700)
    return path


def worker_tmpdir(cwd):
    scratch = private_dir(Path(cwd).resolve() / ".task-tmp")
    return private_dir(scratch / ".tmp")


def lock_file(path, nonblocking=False):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    stream = os.fdopen(fd, "rb+")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
    except BaseException:
        stream.close()
        raise
    return stream


def sanitized_catalog(catalog):
    models = catalog.get("models") if isinstance(catalog, dict) else None
    if not isinstance(models, list) or not models or not all(isinstance(model, dict) for model in models):
        return None
    result = []
    for original in models:
        model = {**original, "input_modalities": ["text"]}
        for name in ("skills", "plugin", "apps"):
            key = f"include_{name}_usage_instructions"
            if key in model:
                model[key] = False
        result.append(model)
    return {"models": result}


def child_environment(home, proxy=None):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("CODEX_BLACKBOX_", "BBX_POOL_"))}
    if proxy is None:
        proxy = dict(line.split("=", 1) for line in (home / ".env").read_text().splitlines() if line)
    for key in list(env):
        if key.lower().endswith("_proxy"):
            del env[key]
    env.update(proxy)
    env["CODEX_HOME"] = str(home)
    return env


def codex_flags(home):
    return [
        *(value for name in ENABLED for value in ("--enable", name)),
        *(value for name in DISABLED for value in ("--disable", name)),
        "-c", "model_catalog_json=" + json.dumps(str(home / "catalog_sanitized.json")),
        "-c", "model_context_window=1000000",
        "-c", "model_auto_compact_token_limit=900000",
        "-c", 'web_search="disabled"',
        "-c", "analytics.enabled=false",
    ]


def config_text(config_dir):
    denied = {
        "~/.gemini/antigravity", "~/.codex", "~/.ssh", "~/.aws", str(config_dir),
        str(Path.home() / ".gemini-codex-runs" / "logs"),
    }
    if log_dir := os.environ.get("CODEX_BLACKBOX_LOG_DIR"):
        denied.add(str(Path(log_dir).expanduser().resolve()))
    return (
        f'default_permissions = "{PROFILE_WORKER}"\n'
        'cli_auth_credentials_store = "file"\n'
        '[agents]\nmax_depth = 1\nmax_threads = 3\n'
        '[skills.bundled]\nenabled = false\n'
        '[shell_environment_policy]\ninherit = "core"\n'
        + "".join(
            f'[permissions.{profile}.filesystem]\n'
            '":root" = "read"\n'
            + ('":project_roots" = { "." = "write" }\n' if profile == PROFILE_WORKER else "")
            + "".join(f"{json.dumps(path)} = \"none\"\n" for path in sorted(denied))
            for profile in (PROFILE_WORKER, PROFILE_READER)
        )
    )


def age(path):
    try:
        return time.time() - path.stat().st_mtime
    except OSError:
        return float("inf")


def request_refresh(config_dir, executable, home):
    stamp = config_dir / "catalog_refresh_attempt"
    if age(stamp) < REFRESH_RETRY_SEC:
        return
    stamp.touch(mode=0o600)
    process = subprocess.Popen(
        [sys.executable, "-B", __file__, "refresh", executable, str(home)],
        cwd=config_dir, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True,
    )
    threading.Thread(target=process.wait, daemon=True).start()


def render_catalog(executable, home, bundled=False):
    command = [executable, "--no-daemon", "debug", "models"]
    if bundled:
        command.append("--bundled")
    result = subprocess.run(
        command, cwd=home, env=child_environment(home), stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, check=True, timeout=30 if bundled else 90,
    )
    return sanitized_catalog(json.loads(result.stdout))


def refresh_catalog(executable, home):
    try:
        updated = render_catalog(executable, home)
        if updated:
            write_json(home / "catalog_refreshed.json", updated)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass


def update_text(path, data):
    if path.is_symlink() or not path.is_file() or path.read_bytes() != data:
        write_private(path, data)


def prepare_home(config_dir, source, executable, gateway):
    from codex_net_gateway import clean_gateway_proxy_env

    with lock_file(config_dir / ".pool-home.lock"):
        home = private_dir(config_dir / "codex-home")
        private_dir(home / "sessions")
        for name in ("skills", "memories"):
            path = home / name
            if path.is_symlink():
                path.unlink()
            elif path.exists():
                shutil.rmtree(path)

        if source.resolve() == home:
            source = Path.home() / ".codex"
        for name in ("auth.json", "version.json"):
            original = source / name
            target = home / name
            if original.is_file():
                # Keep authentication refresh writes inside the isolated home.
                if target.is_file() and not target.is_symlink() and target.stat().st_mtime >= original.stat().st_mtime:
                    continue
                write_private(target, original.read_bytes())
            elif target.is_symlink():
                target.unlink()

        proxy = clean_gateway_proxy_env(str(gateway["bind_host"]), int(gateway["bridge_port"]))
        update_text(home / ".env", "".join(f"{key}={value}\n" for key, value in proxy.items()).encode())
        update_text(home / "config.toml", config_text(config_dir).encode())
        source_cache = source / "models_cache.json"
        refreshed = home / "catalog_refreshed.json"
        catalog = None
        for path in sorted((source_cache, refreshed), key=age):
            catalog = sanitized_catalog(read_json(path))
            if catalog:
                break
        destination = home / "catalog_sanitized.json"
        if not catalog:
            catalog = sanitized_catalog(read_json(destination)) or render_catalog(executable, home, bundled=True)
        if not catalog:
            raise ValueError("No valid Codex model catalog")
        update_text(destination, (json.dumps(catalog, ensure_ascii=False) + "\n").encode())
        if min(age(source_cache), age(refreshed)) > CACHE_MAX_AGE:
            request_refresh(config_dir, executable, home)
        return home


__all__ = [name for name in globals() if not name.startswith("_")] + ["clean_gateway_proxy_env"]


if __name__ == "__main__":
    action, executable, arg, *rest = sys.argv[1:]
    if action == "refresh":
        refresh_catalog(executable, Path(arg))
    elif action == "prepare":
        source = Path(arg).expanduser().resolve() if arg else Path.home() / ".codex"
        print(prepare_home(Path(get_config_dir()), source, executable, json.loads(rest[0])))
    else:
        raise SystemExit(64)
