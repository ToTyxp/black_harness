"""Slot-2 monotonic security guard, top-level guard policy schema, Git fence, and RPC approval contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, Mapping, Optional, Protocol, Tuple

from .json_strict import load_json_strict

if TYPE_CHECKING:
    from .worktree_contract import BranchInstanceSnapshot

AuthKind = Literal["coordinator", "locked", "untrusted"]
SubagentRole = Literal["squad_lead", "deputy"]
VerdictAction = Literal["allow", "abstain", "deny", "ask", "force_ask"]
SandboxMode = Literal["readonly", "cow", "worktree"]
TurnRole = Literal["exec", "review", "worker"]
SandboxAccess = Literal["none", "read", "write"]

GUARD_POLICY_VERSION = 1
GUARD_POLICY_PATH = Path(__file__).resolve().parents[1] / "guard-policy.json"
VALID_SANDBOX_MODES: Tuple[str, ...] = ("readonly", "cow", "worktree")
VALID_TURN_ROLES: Tuple[str, ...] = ("exec", "review", "worker")
VALID_SANDBOX_ACCESS: Tuple[str, ...] = ("none", "read", "write")
_SANDBOX_MODES_SET = frozenset(VALID_SANDBOX_MODES)
_TURN_ROLES_SET = frozenset(VALID_TURN_ROLES)
_SANDBOX_ACCESS_SET = frozenset(VALID_SANDBOX_ACCESS)


def _freeze_str_map(mapping: Mapping[str, Any]) -> Mapping[str, Any]:
    return MappingProxyType({str(key): value for key, value in mapping.items()})


@dataclass(frozen=True)
class GuardPathsPolicy:
    credential_roots: Tuple[str, ...]
    credential_filenames: Tuple[str, ...]
    codex_sensitive_paths: Tuple[str, ...]
    codex_home_sensitive_entries: Tuple[str, ...]
    runs_root: str
    worker_readonly_roots: Tuple[str, ...]
    worker_denied_roots: Tuple[str, ...]


@dataclass(frozen=True)
class HostConfirmationPolicy:
    ask_bbx: Tuple[str, ...]
    force_ask_bbx: Tuple[str, ...]
    force_ask_bbx_flags: Mapping[str, Tuple[str, ...]]
    release_scripts: Tuple[str, ...]
    host_programs: Tuple[str, ...]
    git_force_ask_subcommands: Tuple[str, ...]
    release_rule_files: Tuple[str, ...]


@dataclass(frozen=True)
class HostRolesPolicy:
    squad_lead_bbx: Tuple[str, ...]
    deputy_bbx: Tuple[str, ...]
    coordinator_extra_bbx: Tuple[str, ...]
    codex_subagent_bbx: Tuple[str, ...]


@dataclass(frozen=True)
class SandboxTemplatePolicy:
    name: SandboxMode
    root_access: SandboxAccess
    cwd_access: SandboxAccess
    private_tmp: bool
    network_access: bool
    env_set: Mapping[str, str]


@dataclass(frozen=True)
class RpcRoleSandboxPolicy:
    role: TurnRole
    sandbox: SandboxMode
    git_dir_access: SandboxAccess
    jj_dir_access: SandboxAccess
    allow_git_write: bool
    allow_jj: bool
    graph_git_dir_access: Optional[SandboxAccess] = None
    graph_jj_dir_access: Optional[SandboxAccess] = None

    @property
    def policy_id(self) -> str:
        return f"guard:rpc_roles.{self.role}.{self.sandbox}"


@dataclass(frozen=True)
class GuardPolicy:
    schema_version: int
    paths: GuardPathsPolicy
    host_confirmation: HostConfirmationPolicy
    host_roles: HostRolesPolicy
    sandboxes: Mapping[str, SandboxTemplatePolicy]
    rpc_roles: Mapping[str, Mapping[str, RpcRoleSandboxPolicy]]


@dataclass(frozen=True)
class TurnSandboxRequest:
    role: TurnRole
    sandbox: SandboxMode
    cwd: str
    repo: str
    config_dir: Optional[str] = None
    turn_tmp: Optional[str] = None
    graph_dir: Optional[str] = None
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
    graph_dir: Optional[str] = None
    filesystem: Mapping[str, SandboxAccess] = field(default_factory=dict)
    writable_roots: Tuple[str, ...] = ()
    denied_roots: Tuple[str, ...] = ()
    network_access: bool = False
    env_set: Mapping[str, str] = field(default_factory=dict)
    git_dir_access: SandboxAccess = "read"
    allow_git_write: bool = False
    allow_jj: bool = False

    def __post_init__(self) -> None:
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
            "graph_dir": self.graph_dir,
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
        role = raw.get("role")
        sandbox = raw.get("sandbox")
        git_dir_access = raw.get("git_dir_access")
        if role not in _TURN_ROLES_SET:
            raise ValueError(f"Invalid TurnSandboxPolicy role: {role!r}")
        if sandbox not in _SANDBOX_MODES_SET:
            raise ValueError(f"Invalid TurnSandboxPolicy sandbox: {sandbox!r}")
        if git_dir_access not in _SANDBOX_ACCESS_SET:
            raise ValueError(f"Invalid TurnSandboxPolicy git_dir_access: {git_dir_access!r}")
        fs_raw = raw.get("filesystem")
        env_raw = raw.get("env_set")
        if not isinstance(fs_raw, Mapping) or not isinstance(env_raw, Mapping):
            raise ValueError("TurnSandboxPolicy filesystem and env_set must be objects")
        filesystem: dict[str, SandboxAccess] = {}
        for key, value in fs_raw.items():
            if not isinstance(key, str) or not key or value not in _SANDBOX_ACCESS_SET:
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
        graph_dir = raw.get("graph_dir")
        if turn_tmp is not None and (not isinstance(turn_tmp, str) or not turn_tmp):
            raise ValueError("TurnSandboxPolicy turn_tmp must be null or a non-empty string")
        if graph_dir is not None and (not isinstance(graph_dir, str) or not graph_dir):
            raise ValueError("TurnSandboxPolicy graph_dir must be null or a non-empty string")
        return cls(
            profile_name=raw["profile_name"],
            policy_id=raw["policy_id"],
            role=role,  # type: ignore[arg-type]
            sandbox=sandbox,  # type: ignore[arg-type]
            cwd=raw["cwd"],
            repo=raw["repo"],
            turn_tmp=turn_tmp,
            graph_dir=graph_dir,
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
    base_ref: str = "refs/heads/main"
    delegation_id: str = ""
    delegation_generation: int = 0
    delegation_state: str = ""
    delegation_parent_ref: str = ""
    allowed_scope: Tuple[str, ...] = ()
    active_delegation_scopes: Tuple[str, ...] = ()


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
    graph_dir: str = ""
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

    def resolve_turn_sandbox(self, req: TurnSandboxRequest) -> TurnSandboxPolicy: ...


def _check_keys(value: Any, expected: set[str], field_name: str, *, optional: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"Invalid guard policy {field_name}: expected JSON object")
    allowed = expected | (optional or set())
    keys = set(value.keys())
    if not expected.issubset(keys) or not keys.issubset(allowed):
        raise ValueError(
            f"Invalid guard policy {field_name}: expected {sorted(expected)}, optional {sorted(optional or ())}"
        )
    return value


def _non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip() or "\x00" in value:
        raise ValueError(f"Invalid guard policy {field_name}: expected trimmed non-empty string")
    return value


def _str_tuple(value: Any, field_name: str) -> Tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"Invalid guard policy {field_name}: expected non-empty list")
    items = tuple(_non_empty_str(item, f"{field_name}[]") for item in value)
    if len(set(items)) != len(items):
        raise ValueError(f"Invalid guard policy {field_name}: duplicate entries")
    return items


def _bool_value(value: Any, field_name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"Invalid guard policy {field_name}: expected boolean")
    return value


def _access_value(value: Any, field_name: str) -> SandboxAccess:
    if not isinstance(value, str) or value not in _SANDBOX_ACCESS_SET:
        raise ValueError(f"Invalid guard policy {field_name}: {value!r}")
    return value  # type: ignore[return-value]


def load_guard_policy(path: Path = GUARD_POLICY_PATH) -> GuardPolicy:
    try:
        data = load_json_strict(path.read_text(encoding="utf-8"), phase="guard_policy")
    except Exception as exc:
        raise ValueError(f"Failed to load guard policy {path}: {exc}") from exc

    root = _check_keys(
        data,
        {"schema_version", "paths", "host_confirmation", "host_roles", "sandboxes", "rpc_roles"},
        "root",
    )
    if type(root["schema_version"]) is not int or root["schema_version"] != GUARD_POLICY_VERSION:
        raise ValueError("Unsupported guard policy schema_version")

    raw_paths = _check_keys(
        root["paths"],
        {
            "credential_roots",
            "credential_filenames",
            "codex_sensitive_paths",
            "codex_home_sensitive_entries",
            "runs_root",
            "worker_readonly_roots",
            "worker_denied_roots",
        },
        "paths",
    )
    paths = GuardPathsPolicy(
        credential_roots=_str_tuple(raw_paths["credential_roots"], "paths.credential_roots"),
        credential_filenames=_str_tuple(raw_paths["credential_filenames"], "paths.credential_filenames"),
        codex_sensitive_paths=_str_tuple(raw_paths["codex_sensitive_paths"], "paths.codex_sensitive_paths"),
        codex_home_sensitive_entries=_str_tuple(
            raw_paths["codex_home_sensitive_entries"], "paths.codex_home_sensitive_entries",
        ),
        runs_root=_non_empty_str(raw_paths["runs_root"], "paths.runs_root"),
        worker_readonly_roots=_str_tuple(raw_paths["worker_readonly_roots"], "paths.worker_readonly_roots"),
        worker_denied_roots=_str_tuple(raw_paths["worker_denied_roots"], "paths.worker_denied_roots"),
    )

    raw_confirm = _check_keys(
        root["host_confirmation"],
        {
            "ask_bbx",
            "force_ask_bbx",
            "force_ask_bbx_flags",
            "release_scripts",
            "host_programs",
            "git_force_ask_subcommands",
            "release_rule_files",
        },
        "host_confirmation",
    )
    raw_flags = raw_confirm["force_ask_bbx_flags"]
    if not isinstance(raw_flags, dict) or not raw_flags:
        raise ValueError("Invalid guard policy host_confirmation.force_ask_bbx_flags: expected non-empty object")
    flags_map = {
        _non_empty_str(cmd, "host_confirmation.force_ask_bbx_flags"): _str_tuple(
            vals, f"host_confirmation.force_ask_bbx_flags.{cmd}",
        )
        for cmd, vals in raw_flags.items()
    }
    host_confirmation = HostConfirmationPolicy(
        ask_bbx=_str_tuple(raw_confirm["ask_bbx"], "host_confirmation.ask_bbx"),
        force_ask_bbx=_str_tuple(raw_confirm["force_ask_bbx"], "host_confirmation.force_ask_bbx"),
        force_ask_bbx_flags=MappingProxyType(flags_map),
        release_scripts=_str_tuple(raw_confirm["release_scripts"], "host_confirmation.release_scripts"),
        host_programs=_str_tuple(raw_confirm["host_programs"], "host_confirmation.host_programs"),
        git_force_ask_subcommands=_str_tuple(
            raw_confirm["git_force_ask_subcommands"], "host_confirmation.git_force_ask_subcommands",
        ),
        release_rule_files=_str_tuple(raw_confirm["release_rule_files"], "host_confirmation.release_rule_files"),
    )

    raw_host_roles = _check_keys(
        root["host_roles"],
        {"squad_lead_bbx", "deputy_bbx", "coordinator_extra_bbx", "codex_subagent_bbx"},
        "host_roles",
    )
    host_roles = HostRolesPolicy(
        squad_lead_bbx=_str_tuple(raw_host_roles["squad_lead_bbx"], "host_roles.squad_lead_bbx"),
        deputy_bbx=_str_tuple(raw_host_roles["deputy_bbx"], "host_roles.deputy_bbx"),
        coordinator_extra_bbx=_str_tuple(raw_host_roles["coordinator_extra_bbx"], "host_roles.coordinator_extra_bbx"),
        codex_subagent_bbx=_str_tuple(raw_host_roles["codex_subagent_bbx"], "host_roles.codex_subagent_bbx"),
    )

    raw_sandboxes = _check_keys(root["sandboxes"], set(_SANDBOX_MODES_SET), "sandboxes")
    sandboxes: dict[str, SandboxTemplatePolicy] = {}
    for name in VALID_SANDBOX_MODES:
        entry = _check_keys(
            raw_sandboxes[name],
            {"root_access", "cwd_access", "private_tmp", "network_access", "env_set"},
            f"sandboxes.{name}",
        )
        raw_env = entry["env_set"]
        if not isinstance(raw_env, dict):
            raise ValueError(f"Invalid guard policy sandboxes.{name}.env_set: expected JSON object")
        env_map = {
            _non_empty_str(k, f"sandboxes.{name}.env_set"): _non_empty_str(v, f"sandboxes.{name}.env_set.{k}")
            for k, v in raw_env.items()
        }
        sandboxes[name] = SandboxTemplatePolicy(
            name=name,  # type: ignore[arg-type]
            root_access=_access_value(entry["root_access"], f"sandboxes.{name}.root_access"),
            cwd_access=_access_value(entry["cwd_access"], f"sandboxes.{name}.cwd_access"),
            private_tmp=_bool_value(entry["private_tmp"], f"sandboxes.{name}.private_tmp"),
            network_access=_bool_value(entry["network_access"], f"sandboxes.{name}.network_access"),
            env_set=MappingProxyType(env_map),
        )

    raw_rpc_roles = _check_keys(root["rpc_roles"], set(_TURN_ROLES_SET), "rpc_roles")
    rpc_roles: dict[str, Mapping[str, RpcRoleSandboxPolicy]] = {}
    for role_name in VALID_TURN_ROLES:
        role_block = _check_keys(raw_rpc_roles[role_name], {"sandboxes"}, f"rpc_roles.{role_name}")
        raw_role_sandboxes = role_block["sandboxes"]
        if not isinstance(raw_role_sandboxes, dict) or not raw_role_sandboxes:
            raise ValueError(f"Invalid guard policy rpc_roles.{role_name}.sandboxes: expected non-empty object")
        per_role: dict[str, RpcRoleSandboxPolicy] = {}
        for sb_name, sb_raw in raw_role_sandboxes.items():
            if sb_name not in _SANDBOX_MODES_SET:
                raise ValueError(f"Invalid guard policy rpc_roles.{role_name}.sandboxes.{sb_name}: unknown sandbox")
            sb_entry = _check_keys(
                sb_raw,
                {"git_dir_access", "jj_dir_access", "allow_git_write", "allow_jj"},
                f"rpc_roles.{role_name}.sandboxes.{sb_name}",
                optional={"graph_git_dir_access", "graph_jj_dir_access"},
            )
            git_dir_access = _access_value(
                sb_entry["git_dir_access"], f"rpc_roles.{role_name}.sandboxes.{sb_name}.git_dir_access",
            )
            jj_dir_access = _access_value(
                sb_entry["jj_dir_access"], f"rpc_roles.{role_name}.sandboxes.{sb_name}.jj_dir_access",
            )
            allow_git_write = _bool_value(
                sb_entry["allow_git_write"], f"rpc_roles.{role_name}.sandboxes.{sb_name}.allow_git_write",
            )
            allow_jj = _bool_value(sb_entry["allow_jj"], f"rpc_roles.{role_name}.sandboxes.{sb_name}.allow_jj")
            graph_git_dir_access = (
                _access_value(
                    sb_entry["graph_git_dir_access"],
                    f"rpc_roles.{role_name}.sandboxes.{sb_name}.graph_git_dir_access",
                )
                if "graph_git_dir_access" in sb_entry
                else None
            )
            graph_jj_dir_access = (
                _access_value(
                    sb_entry["graph_jj_dir_access"],
                    f"rpc_roles.{role_name}.sandboxes.{sb_name}.graph_jj_dir_access",
                )
                if "graph_jj_dir_access" in sb_entry
                else None
            )
            template = sandboxes[sb_name]
            if template.cwd_access != "write" and (git_dir_access == "write" or allow_git_write):
                raise ValueError(
                    f"Inconsistent guard policy rpc_roles.{role_name}.sandboxes.{sb_name}: "
                    "read-only sandbox cannot grant Git write access"
                )
            if git_dir_access != "write" and allow_git_write:
                raise ValueError(
                    f"Inconsistent guard policy rpc_roles.{role_name}.sandboxes.{sb_name}: "
                    "allow_git_write requires git_dir_access='write'"
                )
            if sb_name == "worktree" and (graph_git_dir_access is None or graph_jj_dir_access is None):
                raise ValueError(
                    f"Invalid guard policy rpc_roles.{role_name}.sandboxes.worktree: "
                    "graph_git_dir_access and graph_jj_dir_access are required"
                )
            per_role[sb_name] = RpcRoleSandboxPolicy(
                role=role_name,  # type: ignore[arg-type]
                sandbox=sb_name,  # type: ignore[arg-type]
                git_dir_access=git_dir_access,
                jj_dir_access=jj_dir_access,
                allow_git_write=allow_git_write,
                allow_jj=allow_jj,
                graph_git_dir_access=graph_git_dir_access,
                graph_jj_dir_access=graph_jj_dir_access,
            )
        rpc_roles[role_name] = MappingProxyType(per_role)

    return GuardPolicy(
        schema_version=root["schema_version"],
        paths=paths,
        host_confirmation=host_confirmation,
        host_roles=host_roles,
        sandboxes=MappingProxyType(sandboxes),
        rpc_roles=MappingProxyType(rpc_roles),
    )


_POLICY = load_guard_policy()


def get_guard_policy() -> GuardPolicy:
    return _POLICY
