"""Guard capability and handoff contracts."""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, Mapping, Optional, Protocol, Tuple

from contracts.policies.guard_policy import (
    SandboxAccess, SandboxMode, TurnRole, VALID_SANDBOX_ACCESS, VALID_SANDBOX_MODES, VALID_TURN_ROLES,
)
from vocab import MAIN_REF

if TYPE_CHECKING:
    from .worktree_contract import BranchInstanceSnapshot

AuthKind = Literal["coordinator", "locked", "subagent", "untrusted"]
SubagentRole = Literal["squad_lead", "deputy"]
VerdictAction = Literal["allow", "abstain", "deny", "ask", "force_ask"]


def _freeze_str_map(mapping: Mapping[str, Any]) -> Mapping[str, Any]:
    return MappingProxyType({str(key): value for key, value in mapping.items()})


@dataclass(frozen=True)
class TurnSandboxRequest:
    role: TurnRole
    sandbox: SandboxMode
    cwd: str
    repo: str
    config_dir: Optional[str] = None
    turn_tmp: Optional[str] = None
    codex_home: Optional[str] = None
    codex_bin: Optional[str] = None
    profile_name: str = ""


@dataclass(frozen=True)
class TurnSandboxPolicy:
    profile_name: str
    policy_id: str
    role: TurnRole
    sandbox: SandboxMode
    cwd: str
    repo: str
    turn_tmp: Optional[str] = None
    filesystem: Mapping[str, SandboxAccess] = field(default_factory=dict)
    writable_roots: Tuple[str, ...] = ()
    denied_roots: Tuple[str, ...] = ()
    network_access: bool = False
    env_set: Mapping[str, str] = field(default_factory=dict)
    git_dir_access: SandboxAccess = "read"
    allow_git_write: bool = False
    allow_jj: bool = False

    def __post_init__(self) -> None:
        if self.sandbox not in VALID_SANDBOX_MODES:
            raise ValueError("Invalid sandbox for role")
        if self.role == "worker" and (
            self.sandbox != "readonly" or self.network_access or self.turn_tmp is not None or self.writable_roots
            or self.allow_git_write or self.allow_jj or self.git_dir_access != "none" or "write" in self.filesystem.values()
        ):
            raise ValueError("Invalid readonly worker policy")
        object.__setattr__(self, "filesystem", _freeze_str_map(self.filesystem))
        object.__setattr__(self, "writable_roots", tuple(self.writable_roots))
        object.__setattr__(self, "denied_roots", tuple(self.denied_roots))
        object.__setattr__(self, "env_set", _freeze_str_map(self.env_set))

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_name": self.profile_name,
            "policy_id": self.policy_id,
            "role": self.role,
            "sandbox": self.sandbox,
            "cwd": self.cwd,
            "repo": self.repo,
            "turn_tmp": self.turn_tmp,
            "filesystem": dict(self.filesystem),
            "writable_roots": list(self.writable_roots),
            "denied_roots": list(self.denied_roots),
            "network_access": self.network_access,
            "env_set": dict(self.env_set),
            "git_dir_access": self.git_dir_access,
            "allow_git_write": self.allow_git_write,
            "allow_jj": self.allow_jj,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> TurnSandboxPolicy:
        if not isinstance(raw, Mapping):
            raise ValueError("TurnSandboxPolicy payload must be an object")
        if raw.keys() - {f.name for f in fields(cls)}:
            raise ValueError("Unknown TurnSandboxPolicy fields")
        role = raw.get("role")
        sandbox = raw.get("sandbox")
        git_dir_access = raw.get("git_dir_access")
        if role not in VALID_TURN_ROLES:
            raise ValueError(f"Invalid TurnSandboxPolicy role: {role!r}")
        if sandbox not in VALID_SANDBOX_MODES:
            raise ValueError(f"Invalid TurnSandboxPolicy sandbox: {sandbox!r}")
        if git_dir_access not in VALID_SANDBOX_ACCESS:
            raise ValueError(f"Invalid TurnSandboxPolicy git_dir_access: {git_dir_access!r}")
        fs_raw = raw.get("filesystem")
        env_raw = raw.get("env_set")
        if not isinstance(fs_raw, Mapping) or not isinstance(env_raw, Mapping):
            raise ValueError("TurnSandboxPolicy filesystem and env_set must be objects")
        filesystem: dict[str, SandboxAccess] = {}
        for key, value in fs_raw.items():
            if not isinstance(key, str) or not key or value not in VALID_SANDBOX_ACCESS:
                raise ValueError(f"Invalid TurnSandboxPolicy filesystem entry: {key!r}={value!r}")
            filesystem[key] = value  # type: ignore[assignment]
        env_set: dict[str, str] = {}
        for key, value in env_raw.items():
            if not isinstance(key, str) or not key or not isinstance(value, str):
                raise ValueError(f"Invalid TurnSandboxPolicy env_set entry: {key!r}")
            env_set[key] = value
        writable = raw.get("writable_roots")
        denied = raw.get("denied_roots")
        if (
            not isinstance(writable, (list, tuple))
            or not all(isinstance(item, str) and item for item in writable)
            or not isinstance(denied, (list, tuple))
            or not all(isinstance(item, str) and item for item in denied)
        ):
            raise ValueError("TurnSandboxPolicy roots must be lists of non-empty strings")
        for flag_name in ("network_access", "allow_git_write", "allow_jj"):
            if type(raw.get(flag_name)) is not bool:
                raise ValueError(f"TurnSandboxPolicy {flag_name} must be boolean")
        for text_name in ("profile_name", "policy_id", "cwd", "repo"):
            value = raw.get(text_name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"TurnSandboxPolicy {text_name} must be a non-empty string")
        turn_tmp = raw.get("turn_tmp")
        if turn_tmp is not None and (not isinstance(turn_tmp, str) or not turn_tmp):
            raise ValueError("TurnSandboxPolicy turn_tmp must be null or a non-empty string")
        return cls(
            profile_name=raw["profile_name"],
            policy_id=raw["policy_id"],
            role=role,  # type: ignore[arg-type]
            sandbox=sandbox,  # type: ignore[arg-type]
            cwd=raw["cwd"],
            repo=raw["repo"],
            turn_tmp=turn_tmp,
            filesystem=filesystem,
            writable_roots=tuple(writable),
            denied_roots=tuple(denied),
            network_access=raw["network_access"],
            env_set=env_set,
            git_dir_access=git_dir_access,  # type: ignore[arg-type]
            allow_git_write=raw["allow_git_write"],
            allow_jj=raw["allow_jj"],
        )


@dataclass(frozen=True)
class SubagentLock:
    role: SubagentRole
    repo: str = ""
    branch: str = ""
    protect: Tuple[str, ...] = ()
    delegation_id: str = ""
    generation: int = 0
    parent_branch: str = ""


@dataclass(frozen=True)
class BranchWorktreeStatus:
    child_wt: Path
    registered: bool
    protect: Tuple[str, ...] = ()
    base_ref: str = MAIN_REF
    delegation_id: str = ""
    delegation_generation: int = 0
    delegation_state: str = ""
    delegation_parent_ref: str = ""
    allowed_scope: Tuple[str, ...] = ()
    # Each inner tuple is one lease with its own scope and overlap budgets.
    active_delegation_scopes: tuple[tuple[str, ...], ...] = ()
    # Includes submitted and unknown workers until their write reservations close.
    active_worker_scopes: tuple[tuple[str, ...], ...] = ()

    def __post_init__(self) -> None:
        for field in ("active_delegation_scopes", "active_worker_scopes"):
            scopes = getattr(self, field)
            if not isinstance(scopes, tuple) or not all(
                isinstance(scope, tuple) and all(isinstance(pattern, str) for pattern in scope)
                for scope in scopes
            ):
                raise TypeError(f"{field} must be a tuple of path pattern tuples")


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
    subagent: bool = False

    def __post_init__(self) -> None:
        if type(self.subagent) is not bool:
            raise TypeError("HostToolRequest subagent must be boolean")


@dataclass(frozen=True)
class GuardVerdict:
    action: VerdictAction
    reason: str = ""
    identity: Optional[SessionIdentity] = None
    rule: str = ""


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
    role: TurnRole = "exec"
    sandbox: SandboxMode = "readonly"
    turn_tmp: str = ""
    sandbox_policy: Optional[TurnSandboxPolicy] = None


@dataclass(frozen=True)
class RpcApprovalDecision:
    accept: bool
    reason: str = ""
    rule: str = ""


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
        self, req: HostToolRequest, *, subagent: bool = False, branch_binding: BranchBindingLookup,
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

    def resolve_turn_sandbox(self, req: TurnSandboxRequest) -> TurnSandboxPolicy: ...
