"""Validated guard policy schema and loader."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, Mapping, Optional, Tuple

from contracts.primitives.json_strict import loads_strict
from contracts.primitives.path_rules import fold
from contracts.primitives.schema import check_keys, non_empty_str, str_tuple

SandboxMode = Literal["readonly", "cow", "worktree"]
TurnRole = Literal["exec", "review", "worker"]
SandboxAccess = Literal["none", "read", "write"]

GUARD_POLICY_VERSION = 1
GUARD_POLICY_PATH = Path(__file__).resolve().parents[2] / "guard-policy.json"
VALID_SANDBOX_MODES: Tuple[str, ...] = ("readonly", "cow", "worktree")
VALID_TURN_ROLES: Tuple[str, ...] = ("exec", "review", "worker")
VALID_SANDBOX_ACCESS: Tuple[str, ...] = ("none", "read", "write")
_SANDBOX_MODES_SET = frozenset(VALID_SANDBOX_MODES)
_TURN_ROLES_SET = frozenset(VALID_TURN_ROLES)
_SANDBOX_ACCESS_SET = frozenset(VALID_SANDBOX_ACCESS)


@dataclass(frozen=True)
class GuardPathsPolicy:
    credential_roots: Tuple[str, ...]
    credential_filenames: Tuple[str, ...]
    codex_sensitive_paths: Tuple[str, ...]
    codex_home_sensitive_entries: Tuple[str, ...]
    runs_root: str
    worker_readonly_roots: Tuple[str, ...]
    worker_denied_roots: Tuple[str, ...]
    non_coordinator_denied_subpaths: Tuple[Tuple[str, ...], ...]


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
    host_subagent_bbx: Tuple[str, ...]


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
class GuardLimits:
    max_blob_bytes: int
    nested_shell_max_depth: int


@dataclass(frozen=True)
class GuardPolicy:
    schema_version: int
    limits: GuardLimits
    paths: GuardPathsPolicy
    host_confirmation: HostConfirmationPolicy
    host_roles: HostRolesPolicy
    sandboxes: Mapping[str, SandboxTemplatePolicy]
    rpc_roles: Mapping[str, Mapping[str, RpcRoleSandboxPolicy]]


def _bool_value(value: Any, field_name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"Invalid guard policy {field_name}: expected boolean")
    return value


def _access_value(value: Any, field_name: str) -> SandboxAccess:
    if not isinstance(value, str) or value not in _SANDBOX_ACCESS_SET:
        raise ValueError(f"Invalid guard policy {field_name}: {value!r}")
    return value  # type: ignore[return-value]


def _denied_subpaths(value: Any) -> Tuple[Tuple[str, ...], ...]:
    field = "guard policy paths.non_coordinator_denied_subpaths"
    if not isinstance(value, list) or not value:
        raise ValueError(f"Invalid {field}: expected non-empty list")
    paths = []
    for parts in value:
        if not isinstance(parts, list) or not parts:
            raise ValueError(f"Invalid {field}: expected non-empty path")
        path = tuple(fold(non_empty_str(part, field)) for part in parts)
        if any(part in (".", "..") or "/" in part or "\\" in part for part in path):
            raise ValueError(f"Invalid {field}: expected path segments")
        paths.append(path)
    return tuple(paths)


def load_guard_policy(path: Path = GUARD_POLICY_PATH) -> GuardPolicy:
    try:
        data = loads_strict(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise ValueError(f"Failed to load guard policy {path}: {exc}") from exc

    root = check_keys(
        data,
        {"schema_version", "limits", "paths", "host_confirmation", "host_roles", "sandboxes", "rpc_roles"},
        "guard policy root",
    )
    if type(root["schema_version"]) is not int or root["schema_version"] != GUARD_POLICY_VERSION:
        raise ValueError("Unsupported guard policy schema_version")

    raw_limits = check_keys(
        root["limits"], {"max_blob_bytes", "nested_shell_max_depth"}, "guard policy limits",
    )
    for key, value in raw_limits.items():
        if type(value) is not int or value < 1:
            raise ValueError(f"Invalid guard policy limits.{key}: expected positive integer")
    limits = GuardLimits(**raw_limits)

    raw_paths = check_keys(
        root["paths"],
        {
            "credential_roots",
            "credential_filenames",
            "codex_sensitive_paths",
            "codex_home_sensitive_entries",
            "runs_root",
            "worker_readonly_roots",
            "worker_denied_roots",
            "non_coordinator_denied_subpaths",
        },
        "guard policy paths",
    )
    paths = GuardPathsPolicy(
        credential_roots=str_tuple(raw_paths["credential_roots"], "guard policy paths.credential_roots"),
        credential_filenames=str_tuple(raw_paths["credential_filenames"], "guard policy paths.credential_filenames"),
        codex_sensitive_paths=str_tuple(raw_paths["codex_sensitive_paths"], "guard policy paths.codex_sensitive_paths"),
        codex_home_sensitive_entries=str_tuple(
            raw_paths["codex_home_sensitive_entries"], "guard policy paths.codex_home_sensitive_entries",
        ),
        runs_root=non_empty_str(raw_paths["runs_root"], "guard policy paths.runs_root"),
        worker_readonly_roots=str_tuple(raw_paths["worker_readonly_roots"], "guard policy paths.worker_readonly_roots"),
        worker_denied_roots=str_tuple(raw_paths["worker_denied_roots"], "guard policy paths.worker_denied_roots"),
        non_coordinator_denied_subpaths=_denied_subpaths(raw_paths["non_coordinator_denied_subpaths"]),
    )

    raw_confirm = check_keys(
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
        "guard policy host_confirmation",
    )
    raw_flags = raw_confirm["force_ask_bbx_flags"]
    if not isinstance(raw_flags, dict) or not raw_flags:
        raise ValueError("Invalid guard policy host_confirmation.force_ask_bbx_flags: expected non-empty object")
    flags_map = {
        non_empty_str(cmd, "guard policy host_confirmation.force_ask_bbx_flags"): str_tuple(
            vals, f"guard policy host_confirmation.force_ask_bbx_flags.{cmd}",
        )
        for cmd, vals in raw_flags.items()
    }
    host_confirmation = HostConfirmationPolicy(
        ask_bbx=str_tuple(raw_confirm["ask_bbx"], "guard policy host_confirmation.ask_bbx"),
        force_ask_bbx=str_tuple(raw_confirm["force_ask_bbx"], "guard policy host_confirmation.force_ask_bbx"),
        force_ask_bbx_flags=MappingProxyType(flags_map),
        release_scripts=str_tuple(raw_confirm["release_scripts"], "guard policy host_confirmation.release_scripts"),
        host_programs=str_tuple(raw_confirm["host_programs"], "guard policy host_confirmation.host_programs"),
        git_force_ask_subcommands=str_tuple(
            raw_confirm["git_force_ask_subcommands"], "guard policy host_confirmation.git_force_ask_subcommands",
        ),
        release_rule_files=str_tuple(
            raw_confirm["release_rule_files"], "guard policy host_confirmation.release_rule_files",
        ),
    )

    raw_host_roles = check_keys(
        root["host_roles"],
        {"squad_lead_bbx", "deputy_bbx", "coordinator_extra_bbx", "codex_subagent_bbx", "host_subagent_bbx"},
        "guard policy host_roles",
    )
    host_roles = HostRolesPolicy(
        squad_lead_bbx=str_tuple(raw_host_roles["squad_lead_bbx"], "guard policy host_roles.squad_lead_bbx"),
        deputy_bbx=str_tuple(raw_host_roles["deputy_bbx"], "guard policy host_roles.deputy_bbx"),
        coordinator_extra_bbx=str_tuple(
            raw_host_roles["coordinator_extra_bbx"], "guard policy host_roles.coordinator_extra_bbx",
        ),
        codex_subagent_bbx=str_tuple(raw_host_roles["codex_subagent_bbx"], "guard policy host_roles.codex_subagent_bbx"),
        host_subagent_bbx=str_tuple(raw_host_roles["host_subagent_bbx"], "guard policy host_roles.host_subagent_bbx"),
    )

    raw_sandboxes = check_keys(root["sandboxes"], set(_SANDBOX_MODES_SET), "guard policy sandboxes")
    sandboxes: dict[str, SandboxTemplatePolicy] = {}
    for name in VALID_SANDBOX_MODES:
        entry = check_keys(
            raw_sandboxes[name],
            {"root_access", "cwd_access", "private_tmp", "network_access", "env_set"},
            f"guard policy sandboxes.{name}",
        )
        raw_env = entry["env_set"]
        if not isinstance(raw_env, dict):
            raise ValueError(f"Invalid guard policy sandboxes.{name}.env_set: expected JSON object")
        env_map = {
            non_empty_str(k, f"guard policy sandboxes.{name}.env_set"): non_empty_str(
                v, f"guard policy sandboxes.{name}.env_set.{k}",
            )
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

    raw_rpc_roles = check_keys(root["rpc_roles"], set(_TURN_ROLES_SET), "guard policy rpc_roles")
    rpc_roles: dict[str, Mapping[str, RpcRoleSandboxPolicy]] = {}
    for role_name in VALID_TURN_ROLES:
        role_block = check_keys(raw_rpc_roles[role_name], {"sandboxes"}, f"guard policy rpc_roles.{role_name}")
        raw_role_sandboxes = role_block["sandboxes"]
        if not isinstance(raw_role_sandboxes, dict) or not raw_role_sandboxes:
            raise ValueError(f"Invalid guard policy rpc_roles.{role_name}.sandboxes: expected non-empty object")
        per_role: dict[str, RpcRoleSandboxPolicy] = {}
        for sb_name, sb_raw in raw_role_sandboxes.items():
            if sb_name not in _SANDBOX_MODES_SET:
                raise ValueError(f"Invalid guard policy rpc_roles.{role_name}.sandboxes.{sb_name}: unknown sandbox")
            sb_entry = check_keys(
                sb_raw,
                {"git_dir_access", "jj_dir_access", "allow_git_write", "allow_jj"},
                f"guard policy rpc_roles.{role_name}.sandboxes.{sb_name}",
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
        limits=limits,
        paths=paths,
        host_confirmation=host_confirmation,
        host_roles=host_roles,
        sandboxes=MappingProxyType(sandboxes),
        rpc_roles=MappingProxyType(rpc_roles),
    )


_POLICY = load_guard_policy()


def get_guard_policy() -> GuardPolicy:
    return _POLICY
