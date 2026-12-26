"""Constrain AGY relay turns to the exact squad launch or continuation requested."""

from pathlib import Path
from typing import Mapping

from contracts.ports.guard_contract import BranchBindingLookup, GuardVerdict, HostToolRequest, SessionIdentity
from contracts.ports.lead_contract import LEAD_TIERS, RELAY_RESUME, SQUAD_AGENT
from contracts.primitives.json_strict import loads_strict

from ._auth import authenticate
from .policy import normalize_protected_globs


def relay_verdict(req: HostToolRequest, identity: SessionIdentity,
                  binding: BranchBindingLookup | None) -> GuardVerdict:
    denied = GuardVerdict("deny", "Relay may only contact its registered squad lead.", identity, "guard:host.relay_denied")
    if identity.kind != "coordinator" or binding is None:
        return denied
    try:
        request = loads_strict(req.last_user_input)
        action, prompt = request["bbx_relay"], request["lock"]
        lock = authenticate(HostToolRequest("invoke_subagent", last_user_input=prompt)).lock
        if not lock or lock.role != "squad_lead" or Path(lock.repo).resolve() != Path(req.cwd or req.workspace).resolve():
            return denied
        status = binding.resolve_child_worktree(Path(lock.repo), lock.branch)
        if (not status or status.registered is not True or status.delegation_id != ""
                or normalize_protected_globs(status.protect) != lock.protect):
            return denied
        args = req.args
        if action == "start" and req.tool_name == "invoke_subagent":
            specs = args.get("Subagents", [args])
            if not isinstance(specs, list) or len(specs) != 1 or not isinstance(specs[0], Mapping):
                return denied
            spec = specs[0]
            if (spec.get("TypeName") == SQUAD_AGENT and spec.get("Prompt") == prompt
                    and request["tier"] in LEAD_TIERS and spec.get("Model", "inherit") == request["tier"]
                    and not spec.get("Workspace")):
                return GuardVerdict("abstain", identity=identity)
        if (action in RELAY_RESUME and req.tool_name == "send_message"
                and args.get("Recipient") == request["recipient"]
                and args.get("Message") == RELAY_RESUME[action]):
            return GuardVerdict("abstain", identity=identity)
    except Exception:
        return denied
    return denied
