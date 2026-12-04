"""Slot-2 monotonic security guard, subagent lock, Git fence, and RPC approval contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Optional, Protocol, Tuple

AuthKind = Literal["coordinator", "locked", "untrusted"]
SubagentRole = Literal["worker", "reviewer", "squad_lead"]
VerdictAction = Literal["allow", "abstain", "deny", "ask", "force_ask"]

# Injected by assembly/ so security_guard validates (repo, run_id, slice_id, worktree) without importing worktree_occ.
SliceBindingLookup = Callable[[Path, str, str, Path], bool]


@dataclass(frozen=True)
class SubagentLock:
    role: SubagentRole
    task: str
    wt: str
    repo: str = ""


@dataclass(frozen=True)
class SessionIdentity:
    kind: AuthKind
    lock: Optional[SubagentLock] = None
    reason: str = ""


@dataclass(frozen=True)
class HostToolRequest:
    tool_name: str
    args: Mapping[str, Any] = field(default_factory=dict)
    cwd: str = ""
    workspace: str = ""
    transcript_path: str = ""
    last_user_input: str = ""
    conversation_id: str = ""


@dataclass(frozen=True)
class GuardVerdict:
    action: VerdictAction
    reason: str = ""
    identity: Optional[SessionIdentity] = None


@dataclass(frozen=True)
class ExtractedBbxCommand:
    subcommand: str
    options: Mapping[str, str] = field(default_factory=dict)
    positionals: Tuple[str, ...] = ()
    repo_path: str = ""


@dataclass(frozen=True)
class RpcApprovalRequest:
    method: str
    params: Mapping[str, Any] = field(default_factory=dict)
    cwd: str = ""
    repo: str = ""
    readonly: bool = True
    config_dir: str = ""


@dataclass(frozen=True)
class RpcApprovalDecision:
    accept: bool
    wire_payload: Mapping[str, Any] = field(default_factory=dict)
    reason: str = ""


class SecurityGuardPort(Protocol):
    """Monotonic Slot-2 security boundary across host hooks, worker sandboxes, and Git stores."""

    def authenticate(self, req: HostToolRequest) -> SessionIdentity: ...

    def evaluate_host_tool(
        self,
        req: HostToolRequest,
        *,
        slice_lookup: Optional[SliceBindingLookup] = None,
    ) -> GuardVerdict: ...

    def classify_bbx_command(self, command: str, cwd: str) -> Optional[ExtractedBbxCommand]: ...

    def evaluate_rpc_approval(self, req: RpcApprovalRequest) -> RpcApprovalDecision: ...

    def check_git_fence(self, repo_git: Path) -> None: ...

    def worker_seatbelt_denied_paths(
        self,
        config_dir: Optional[Path] = None,
        *,
        home: Optional[Path] = None,
    ) -> frozenset[str]: ...
