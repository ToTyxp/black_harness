"""Adjustable defaults shared by BBX hooks, runtime, and workspace tooling."""

import ipaddress
import re

# 1. Workspace Mode & Autopilot Gate Knobs
DEFAULT_WORKSPACE_PAUSED = False
DEFAULT_WORKSPACE_AUTOPILOT = True

AUTOPILOT_CONFIRM_SUBCMDS = frozenset({"merge-main"})
AUTOPILOT_CONFIRM_SCRIPTS = frozenset({"publish-plugin-release.sh"})
AUTOPILOT_CONFIRM_GIT_SUBCMDS = frozenset({"push"})

# 2. Models, Role Defaults & Runtime Thresholds
DEFAULT_SOL_MODEL = "gpt-6.2-sol"
DEFAULT_ASTRA_MODEL = "gpt-6.2-astra"
DEFAULT_TRIAGE_MODEL = DEFAULT_SOL_MODEL
MODEL_NAME_PATTERN = r"[A-Za-z0-9._:-]{1,64}"

ROLE_DEFAULTS = {
    "sol": (DEFAULT_SOL_MODEL, "xhigh", "ultrafast"),
    "astra": (DEFAULT_ASTRA_MODEL, "max", "fast"),
    "reviewer": (DEFAULT_ASTRA_MODEL, "medium", "fast"),
    "plan-audit": (DEFAULT_ASTRA_MODEL, "medium", "fast"),
}
DEFAULT_BASE_COMPACTIONS = 1
DEFAULT_MAX_SOL_EXTENSIONS = 1
DEFAULT_POOL_IDLE_SEC = 1800
DEFAULT_VERIFY_TIMEOUT_SEC = 600
MAX_STAGED_BLOB_BYTES = 2 * 1024 * 1024

DEFAULT_MAX_WALL_SEC = 0.0
DEFAULT_IDLE_TIMEOUT_SEC = 300.0
DEFAULT_TOOL_MAX_SEC = 3600.0
DEFAULT_MAX_CONSEC_NET_ERRS = 5

# 3. Local Loopback Proxy & Launchd Service Labels
DEFAULT_BBX_PROXY_HOST = "127.0.0.1"
DEFAULT_BBX_PROXY_PORT = 18795
DEFAULT_PROXY_TCP_TIMEOUT_MS = 1000
TRIAGE_TIMER_LAUNCHD_LABEL = "com.gemini-codex.triage-mailer"
LAUNCHD_LABEL_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}"
DEFAULT_RELEASE_DRAIN_SEC = 600

DEFAULT_ALERT_COOLDOWN_SEC = 86400
DEFAULT_ALERT_MAX_RETRIES = 5
DEFAULT_TELEMETRY_RETENTION_DAYS = 30
DEFAULT_SMTP_PORT = 465
DEFAULT_SMTP_MODE = "ssl"

DEFAULT_RETRY_REPORT_DAYS = 3
RETRY_JOURNAL_FILENAME = "retries.jsonl"
RETRY_EVIDENCE_EXCERPT_LIMIT = 400
DEFAULT_SIMPLIFICATION_COMMIT_INTERVAL = 10
SIMPLIFICATION_PATROL_LAUNCHD_LABEL = "com.gemini-codex.simplification-patrol"
DEFAULT_SIMPLIFICATION_PATROL_HOUR = 22
DEFAULT_SIMPLIFICATION_PATROL_MINUTE = 0

# 4. Black-Box Atlas & Control Panel Defaults
ATLAS_MAX_NODES = 24
ATLAS_DISPLAY_TEXT_LIMIT = 160
ATLAS_RAW_CELL_LIMIT = 4096
ATLAS_SIGNATURE_PREVIEW_LIMIT = 2

UI_FONT_SIZE_MIN = 11
UI_FONT_SIZE_MAX = 16
UI_FONT_SIZE_DEFAULT = 13
UI_FONT_SIZE_SPEC = {"min": UI_FONT_SIZE_MIN, "max": UI_FONT_SIZE_MAX, "default": UI_FONT_SIZE_DEFAULT}


def normalize_ui_font_size(value: object) -> int:
    if type(value) is not int:
        return UI_FONT_SIZE_DEFAULT
    return min(UI_FONT_SIZE_MAX, max(UI_FONT_SIZE_MIN, value))


def default_slash_commands(autopilot_default=None):
    if autopilot_default is None:
        autopilot_default = DEFAULT_WORKSPACE_AUTOPILOT
    autopilot_hint = (
        "默认 on，支持 /bbx-auto off 关闭" if autopilot_default else "默认 off，支持 /bbx-auto on 开启"
    )
    return (
        {
            "cmd": "/bbx-panel",
            "label": "项目控制台",
            "desc": "打开实时控制台，使用 pause / resume 暂停或恢复项目流程并只读查看状态",
        },
        {
            "cmd": "/bbx-auto",
            "label": "全自动推荐模式",
            "desc": f"查询或切换当前工作区首尾双锚点全自动推荐模式（{autopilot_hint}）",
        },
        {
            "cmd": "/bbx-map",
            "label": "黑盒地图升级",
            "desc": "诊断旧仓模块漂移，同步 docs/architecture.md 并刷新拓扑与公开接口地图",
        },
        {
            "cmd": "/bbx-plan-max",
            "label": "只读计划核验",
            "desc": "按需调用只读单席核验实施计划（feasibility_gaps + horizon_tradeoffs）",
        },
    )


SLASH_COMMANDS = default_slash_commands()

# 5. Release Snapshot Contract SSOT
RELEASE_RULE_FILES = ("GEMINI.md", "WORKFLOWS.md", "REPO_HYGIENE.md")
RELEASE_REQUIRED_FILES = (
    "plugin.json",
    "hooks.json",
    "runtime/bbx.py",
    "runtime/bbx_errors.py",
    "runtime/bbx_rounds.py",
    "runtime/bbx_delivery.py",
    "runtime/bbx_review.py",
    "runtime/bbx_git.py",
    "runtime/bbx_ledger.py",
    "runtime/bbx_retries.py",
    "runtime/bbx_hygiene_cursor.py",
    "runtime/bbx_adapters.py",
    "runtime/bbx_codex_pool.py",
    "runtime/hooks/commit-msg",
    "scripts/init_repo_hygiene.py",
    "scripts/hygiene_checks/__init__.py",
    "scripts/hygiene_checks/ratchet.py",
    "scripts/hygiene_checks/markdown_sources.py",
    "scripts/hygiene_checks/docs_history.py",
    "scripts/hygiene_checks/check_docs_and_notes.py",
    "scripts/hygiene_checks/check_repo_layout.py",
)
RELEASE_EXECUTABLE_FILES = ("runtime/hooks/commit-msg",)


def _snapshot_file_lists(root):
    import ast

    legacy_v9 = {
        "RELEASE_REQUIRED_FILES": (
            "plugin.json",
            "hooks.json",
            "runtime/bbx.py",
            "runtime/bbx_git.py",
            "runtime/bbx_ledger.py",
            "runtime/bbx_adapters.py",
            "runtime/bbx_codex_pool.py",
            "runtime/hooks/commit-msg",
        ),
        "RELEASE_EXECUTABLE_FILES": ("runtime/hooks/commit-msg",),
    }
    legacy_pre_v9 = {
        "RELEASE_REQUIRED_FILES": ("plugin.json", "hooks.json", "runtime/bbx_codex_pool.py"),
        "RELEASE_EXECUTABLE_FILES": (),
    }
    fallback = legacy_pre_v9 if (root / "runtime" / "worktree.sh").is_file() else legacy_v9
    try:
        source = (root / "guards" / "defaults.py").read_bytes()
    except FileNotFoundError:
        return fallback
    # Read the snapshot's manifest as data before any of its code is run.
    found = {}
    for statement in ast.parse(source).body:
        if isinstance(statement, ast.Assign):
            for target in statement.targets:
                if isinstance(target, ast.Name) and target.id in legacy_v9:
                    value = ast.literal_eval(statement.value)
                    if not isinstance(value, (tuple, list)) or any(not isinstance(name, str) for name in value):
                        raise ValueError(f"Invalid snapshot file list: {target.id}")
                    found[target.id] = value
    if "RELEASE_REQUIRED_FILES" not in found:
        return fallback
    return {
        "RELEASE_REQUIRED_FILES": found["RELEASE_REQUIRED_FILES"],
        "RELEASE_EXECUTABLE_FILES": found.get("RELEASE_EXECUTABLE_FILES", fallback["RELEASE_EXECUTABLE_FILES"]),
    }


def validate_release_snapshot(root):
    """Check the fixed snapshot invariants and the snapshot's own file lists."""
    import os
    from pathlib import Path
    import stat

    root = Path(root)
    if not stat.S_ISDIR(root.lstat().st_mode):
        raise ValueError(f"Expected a release directory: {root}")
    rules = root / "rules"
    expected = set(RELEASE_RULE_FILES)
    if (rules.is_symlink() or not rules.is_dir() or {entry.name for entry in rules.iterdir()} != expected
            or any((rules / name).is_symlink() or not (rules / name).is_file() for name in expected)):
        raise ValueError(f"plugin/rules must contain only {', '.join(sorted(expected))}")

    def fail_walk(error):
        raise error

    for directory, dirs, files in os.walk(root, onerror=fail_walk):
        for path in (Path(directory), *(Path(directory) / name for name in dirs + files)):
            mode = path.lstat().st_mode
            if mode & 0o222 or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                raise ValueError(f"Expected a read-only release entry: {path}")

    manifest = _snapshot_file_lists(root)
    executables = set(manifest["RELEASE_EXECUTABLE_FILES"])
    for name in dict.fromkeys((*manifest["RELEASE_REQUIRED_FILES"], *executables)):
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"Invalid release file path: {name}")
        path = root / relative
        if not path.is_file():
            raise ValueError(f"Missing release file {name}")
        if name in executables and not path.stat().st_mode & 0o111:
            raise ValueError(f"Release file is not executable: {name}")


def resolve_entry_paused(entry):
    if not isinstance(entry, dict):
        return DEFAULT_WORKSPACE_PAUSED
    paused = entry.get("paused")
    if isinstance(paused, bool):
        return paused
    modes = (entry.get("mode"), entry.get("workspace_mode"), entry.get("effective_mode"))
    if "paused" in modes:
        return True
    if "active" in modes:
        return False
    return DEFAULT_WORKSPACE_PAUSED


def resolve_entry_autopilot(entry, *, has_workspace=True):
    if not has_workspace:
        return False
    if not isinstance(entry, dict):
        return DEFAULT_WORKSPACE_AUTOPILOT
    autopilot = entry.get("autopilot")
    return autopilot if isinstance(autopilot, bool) else DEFAULT_WORKSPACE_AUTOPILOT


def validate_launchd_label(label) -> str:
    if (not isinstance(label, str) or not re.fullmatch(LAUNCHD_LABEL_PATTERN, label)
            or ".." in label or "/" in label or "\\" in label):
        raise ValueError(f"Invalid launchd label: {label!r}")
    return label


def loopback_proxy_host(host: str) -> str:
    if not isinstance(host, str):
        raise ValueError("Proxy host must be a literal loopback IP address")
    raw = host.strip()
    if raw.startswith("[") or raw.endswith("]"):
        if not (raw.startswith("[") and raw.endswith("]")):
            raise ValueError("Bracketed IPv6 proxy host must have matching brackets")
        raw = raw[1:-1]
        if ":" not in raw:
            raise ValueError("Brackets are only valid around IPv6 literal addresses")
    address = ipaddress.ip_address(raw)
    clean_host = str(address)
    if not address.is_loopback or "%" in clean_host:
        raise ValueError("Proxy host must be a literal loopback IP address without a scope ID")
    return clean_host
