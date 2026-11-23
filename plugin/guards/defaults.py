"""Adjustable defaults shared by BBX hooks, runtime, and workspace tooling."""

DEFAULT_WORKSPACE_PAUSED = False
DEFAULT_WORKSPACE_AUTOPILOT = True

AUTOPILOT_CONFIRM_SUBCMDS = frozenset({"merge-main"})
AUTOPILOT_CONFIRM_SCRIPTS = frozenset({"publish-plugin-release.sh"})
AUTOPILOT_CONFIRM_GIT_SUBCMDS = frozenset({"push"})

DEFAULT_SOL_MODEL = "gpt-6.2-sol"
DEFAULT_ASTRA_MODEL = "gpt-6.2-astra"
ROLE_DEFAULTS = {
    "sol": (DEFAULT_SOL_MODEL, "xhigh", "ultrafast"),
    "astra": (DEFAULT_ASTRA_MODEL, "max", "fast"),
    "reviewer": (DEFAULT_ASTRA_MODEL, "medium", "fast"),
    "plan-audit": (DEFAULT_ASTRA_MODEL, "medium", "fast"),
}
DEFAULT_MAX_WALL_SEC = 0.0
DEFAULT_IDLE_TIMEOUT_SEC = 300.0
DEFAULT_TOOL_MAX_SEC = 3600.0
DEFAULT_MAX_CONSEC_NET_ERRS = 5

ATLAS_MAX_NODES = 24
ATLAS_DISPLAY_TEXT_LIMIT = 160
ATLAS_RAW_CELL_LIMIT = 4096
ATLAS_SIGNATURE_PREVIEW_LIMIT = 2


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
    return entry.get("autopilot", DEFAULT_WORKSPACE_AUTOPILOT) is True
