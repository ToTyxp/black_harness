"""Slot-2 monotonic security guard, subagent lock, Git fence, and RPC approval contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Mapping, Optional, Protocol, Tuple

if TYPE_CHECKING:
    from .worktree_contract import BranchInstanceSnapshot

AuthKind = Literal["coordinator", "locked", "untrusted"]
SubagentRole = Literal["squad_lead"]
VerdictAction = Literal["allow", "abstain", "deny", "ask", "force_ask"]


@dataclass(frozen=True)
class SubagentLock:
    role: SubagentRole
    repo: str = ""
    branch: str = ""
    protect: Tuple[str, ...] = ()


@dataclass(frozen=True)
class BranchWorktreeStatus:
    child_wt: Path
    registered: bool
    protect: Tuple[str, ...] = ()
    base_ref: str = "refs/heads/main"


class BranchBindingLookup(Protocol):
    def active_branch(self, repo: Path, branch: str) -> BranchInstanceSnapshot: ...

    def resolve_child_worktree(self, repo: Path, branch: str) -> Optional[BranchWorktreeStatus]: ...

    def run_matches_branch(
        self,
        repo: Path,
        run_id: str,
        branch: str,
        required_protect: Tuple[str, ...] = (),
        *,
        slice_patch: Optional[Tuple[str, Mapping[str, Any]]] = None,
    ) -> bool:
        """Check branch ownership and protection, optionally on one slice after applying the patch."""
        ...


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


RPC_COMMAND_APPROVAL = "item/commandExecution/requestApproval"
RPC_FILE_CHANGE_APPROVAL = "item/fileChange/requestApproval"
RPC_PERMISSIONS_APPROVAL = "item/permissions/requestApproval"
RPC_APPROVAL_METHODS = frozenset({RPC_COMMAND_APPROVAL, RPC_FILE_CHANGE_APPROVAL, RPC_PERMISSIONS_APPROVAL})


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
    reason: str = ""


class SecurityGuardPort(Protocol):
    """Monotonic Slot-2 security boundary across host hooks, worker sandboxes, and Git stores."""

    def authenticate(self, req: HostToolRequest) -> SessionIdentity: ...

    def evaluate_host_tool(
        self,
        req: HostToolRequest,
        *,
        branch_binding: Optional[BranchBindingLookup] = None,
    ) -> GuardVerdict: ...

    def inspect_codex_tool(
        self, req: HostToolRequest, *, subagent: bool, branch_binding: BranchBindingLookup,
    ) -> GuardVerdict:
        """Add restrictions to Codex permissions. Never authenticate a session or grant access."""
        ...

    def validate_verify_command(self, command: str, cwd: str) -> Optional[str]: ...

    def validate_bbx_paths(
        self, subcommand: str, args: Mapping[str, Any], cwd: str, *, child_wt: Optional[Path] = None,
        review_archive: bool = False,
    ) -> Optional[str]: ...

    def classify_bbx_command(self, command: str, cwd: str) -> Optional[ExtractedBbxCommand]: ...

    def evaluate_rpc_approval(self, req: RpcApprovalRequest) -> RpcApprovalDecision: ...

    def check_git_fence(self, repo_git: Path) -> None: ...

    def worker_seatbelt_denied_paths(
        self,
        config_dir: Optional[Path] = None,
        *,
        home: Optional[Path] = None,
    ) -> frozenset[str]: ...
