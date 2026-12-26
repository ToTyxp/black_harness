"""Issue one immutable filesystem and RPC policy for a turn."""

from __future__ import annotations

import os
from pathlib import Path

from contracts.policies.guard_policy import SandboxAccess, get_guard_policy
from contracts.primitives.path_rules import fold
from contracts.primitives.runtime_env import (
    resolve_canonical_path, resolve_codex_bin, resolve_config_dir, resolve_host_home, resolve_log_dir, resolve_plugins_dir,
    resolve_releases_dir, resolve_runtime_bin_override, resolve_smoke_tmpdir, toolchain_env,
)
from contracts.ports.guard_contract import TurnSandboxPolicy, TurnSandboxRequest

from .policy import RUNS_ROOT, expand_path, path_forms, within, worker_readonly_paths, worker_seatbelt_denied_paths


def _directory(raw: str | None, name: str) -> str:
    if not isinstance(raw, str) or not os.path.isabs(raw) or "\0" in raw:
        raise ValueError(f"{name} requires an absolute directory")
    path = str(resolve_canonical_path(raw))
    if path == os.sep:
        raise ValueError(f"{name} cannot be the filesystem root")
    return path


def _overlap(left: str, right: str) -> bool:
    return any(
        within(fold(a), fold(b)) or within(fold(b), fold(a))
        for a in path_forms(left) for b in path_forms(right)
    )


def _host_reservations(home: Path) -> tuple[str, ...]:
    """Host overrides reserve paths against writable scratch, never grant execution trust."""
    paths = [resolve_config_dir(), resolve_log_dir(), resolve_releases_dir(), resolve_plugins_dir()]
    if smoke := resolve_smoke_tmpdir():
        paths.append(smoke)
    if runtime := resolve_runtime_bin_override():
        paths.append(Path(expand_path(runtime, home)))
    codex = resolve_codex_bin()
    if os.sep in codex:
        paths.append(Path(codex))
    return tuple(map(str, paths))


def resolve_turn_sandbox(req: TurnSandboxRequest) -> TurnSandboxPolicy:
    policy = get_guard_policy()
    try:
        template = policy.sandboxes[req.sandbox]
        role = policy.rpc_roles[req.role][req.sandbox]
    except KeyError as exc:
        raise ValueError(f"Unsupported turn role/sandbox: {req.role}/{req.sandbox}") from exc

    home = resolve_host_home()
    cwd = _directory(req.cwd, "cwd")
    repo = _directory(req.repo, "repo")
    config = Path(_directory(req.config_dir, "config_dir")) if req.config_dir else None
    denied = worker_seatbelt_denied_paths(
        config, home=home, codex_home=req.codex_home, codex_bin=req.codex_bin, checkout=cwd,
    )
    readonly = worker_readonly_paths(home)
    git_dir = os.path.join(cwd, ".git")
    filesystem: dict[str, SandboxAccess] = {":root": template.root_access}
    env = dict(template.env_set)
    writable = []
    graph = None
    if req.sandbox == "worktree":
        graph = _directory(req.graph_dir, "graph_dir")
        if _overlap(graph, cwd):
            raise ValueError("graph_dir must be independent of the worker checkout")
        filesystem[os.path.join(graph, ".git")] = role.graph_git_dir_access
        filesystem[os.path.join(graph, ".jj")] = role.graph_jj_dir_access
    if template.cwd_access != template.root_access:
        filesystem[cwd] = template.cwd_access
    if template.cwd_access == "write":
        if _overlap(cwd, repo):
            raise ValueError("Writable checkout overlaps the host repository")
        if any(within(fold(cwd), fold(root)) for root in denied | readonly):
            raise ValueError("Writable checkout is under a protected root")
        writable.append(cwd)
        filesystem[git_dir] = role.git_dir_access
        if graph or os.path.lexists(os.path.join(cwd, ".jj")):
            filesystem[os.path.join(cwd, ".jj")] = role.jj_dir_access
        for root in readonly:
            if within(root, cwd):
                filesystem[root] = "read"

    tmp = None
    if template.private_tmp:
        tmp = _directory(req.turn_tmp, "turn_tmp")
        reserved = (*denied, *readonly, *_host_reservations(home), expand_path(RUNS_ROOT, home),
                    str(config) if config else None, req.codex_bin,
                    cwd, repo, graph, "/tmp", "/private/tmp")
        shared = os.environ.get("TMPDIR")
        if (shared and tmp == str(resolve_canonical_path(shared))) or any(
            root and _overlap(req.turn_tmp, root) for root in reserved
        ):
            raise ValueError("turn_tmp overlaps a protected or shared directory")
        writable.append(tmp)
        filesystem[tmp] = "write"
        env["TMPDIR"] = tmp
        env.update(toolchain_env(Path(tmp)))
    elif req.turn_tmp:
        raise ValueError("This sandbox cannot use a writable turn_tmp")

    # A more specific rule must never reopen a descendant of a local deny root.
    for path in tuple(filesystem):
        if path != ":root" and any(within(path, root) for root in denied):
            del filesystem[path]
    filesystem.update(dict.fromkeys(sorted(denied), "none"))
    if any(within(fold(path), fold(root)) for path in path_forms(git_dir) for root in denied):
        filesystem[git_dir] = "none"
    git_access = filesystem.get(git_dir, role.git_dir_access)
    return TurnSandboxPolicy(
        profile_name=req.profile_name or f"bbx_{req.role}_{req.sandbox}", policy_id=role.policy_id,
        role=req.role, sandbox=req.sandbox, cwd=cwd, repo=repo, turn_tmp=tmp, graph_dir=graph,
        filesystem=filesystem, writable_roots=tuple(writable), denied_roots=tuple(sorted(denied)),
        network_access=template.network_access, env_set=env, git_dir_access=git_access,
        allow_git_write=role.allow_git_write and git_access == "write", allow_jj=role.allow_jj,
    )
