"""Validate captured Codex thread setup, RPC routing and approval decisions."""

from collections import defaultdict
from dataclasses import dataclass
import hashlib
from pathlib import PurePosixPath
import posixpath

from .auditor_commands import approval_paths, command_parts, command_paths, command_text, human_command, sensitive_path, shell_commands
from .auditor_input import obj, pick
from .rpc_capture import identifiers

THREAD_METHODS = {"thread/start", "thread/resume"}
PROMPT_HASHES = {"bbx_isolated": ("worker_sha256", "code_reviewer_sha256"),
                 "bbx_readonly": ("reviewer_sha256",)}
PERMISSION_METHOD = "item/permissions/requestApproval"
LEGACY_APPROVALS = {"execCommandApproval", "applyPatchApproval"}
APPROVAL_METHODS = LEGACY_APPROVALS | {PERMISSION_METHOD, "item/commandExecution/requestApproval",
                                      "item/fileChange/requestApproval"}


@dataclass
class Message:
    frame: object
    method: str | None
    rpc_id: str | int | None
    thread: str | int | None
    turn: str | int | None
    params: dict
    result: dict
    response: bool
    error: bool


def _messages(ev):
    for frame in ev.get("rpc_in", "rpc_out"):
        data = frame.data
        wire = obj(pick(data, "message", "rpc", "body")) or data
        params = obj(pick(wire, "params", "request"))
        result = obj(pick(wire, "result", "response"))
        response = any(key in wire for key in ("result", "response", "error"))
        if not params and not response and wire is data:
            params = data
        matches = identifiers(result if response else params)
        rpc_id = pick(data, "rpc_id", "rpcId")
        if rpc_id is None:
            rpc_id = wire.get("id")
        method = pick(wire, "method") or data.get("method")
        yield Message(frame, method if isinstance(method, str) else None, _id(rpc_id),
                      _id(pick(data, "thread_id", "threadId")) or matches[0],
                      _id(pick(data, "turn_id", "turnId")) or matches[1],
                      params, result, response, wire.get("error") is not None)


def _id(value):
    return value if type(value) in (int, str) and value != "" else None


def _opposite(direction):
    return "rpc_out" if direction == "rpc_in" else "rpc_in"


def _dispatch(msg):
    return _id(pick(msg.frame.data, "dispatch_id", "dispatchId"))


def _match_request(candidates, response):
    dispatch = _dispatch(response)
    scores = []
    for index, request in enumerate(candidates):
        if response.method is not None and response.method != request.method:
            continue
        request_dispatch = _dispatch(request)
        if dispatch is not None and request_dispatch is not None and dispatch != request_dispatch:
            continue
        scores.append((
            dispatch is not None and request_dispatch == dispatch,
            response.thread is not None and request.thread == response.thread,
            response.turn is not None and request.turn == response.turn,
            index,
        ))
    return max(scores)[-1] if scores else None


def _exchange(messages):
    pending = defaultdict(list)
    for msg in messages:
        if msg.rpc_id is None:
            continue
        direction = msg.frame.event
        if msg.response:
            candidates = pending[(_opposite(direction), msg.rpc_id)]
            index = _match_request(candidates, msg)
            if index is not None:
                yield candidates.pop(index), msg
        elif msg.method:
            pending[(direction, msg.rpc_id)].append(msg)
    for items in pending.values():
        yield from ((msg, None) for msg in items)


def _thread_setup(ev):
    for msg in _messages(ev):
        if msg.frame.event == "rpc_in" and not msg.response and msg.method in THREAD_METHODS:
            yield msg


def _thread_parents(messages):
    parents = {}
    for msg in messages:
        if msg.frame.event != "rpc_out" or msg.method != "thread/started" or msg.response:
            continue
        thread = obj(msg.params.get("thread"))
        source = obj(pick(thread, "source") or msg.params.get("source"))
        spawn = obj(pick(obj(source.get("subAgent")), "thread_spawn", "threadSpawn"))
        parent = _id(pick(spawn, "parent_thread_id", "parentThreadId"))
        child = _id(thread.get("id")) or msg.thread
        if child is not None and parent is not None and child != parent:
            parents[child] = parent
    return parents


def _lineage(thread, parents):
    seen = set()
    while thread is not None and thread not in seen:
        yield thread
        seen.add(thread)
        thread = parents.get(thread)


def _profile(params):
    profile = pick(params, "permissions", "permissionProfile", "permission_profile", "profile")
    if isinstance(profile, dict):
        profile = pick(profile, "profile", "id", "name")
    return profile if isinstance(profile, str) else None


def _prompt_hashes(instructions):
    body = instructions.rstrip("\r\n")
    return {hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()
            for text in (instructions, body, body + "\n")}


def developer_prompt(ev, check):
    prompts = obj(ev.manifest.get("expected_prompts"))
    for msg in _thread_setup(ev):
        profile = _profile(msg.params)
        instructions = pick(msg.params, "developerInstructions", "developer_instructions")
        if msg.method == "thread/resume" and instructions is None:
            continue
        if profile is None:
            check.need("RPC 线程权限角色", [msg.frame])
            continue
        if profile not in PROMPT_HASHES:
            continue
        if not isinstance(instructions, str) or not instructions:
            check.fail("角色线程的 developerInstructions 缺失或为空", [msg.frame])
            continue
        check.cover("rpc_thread_start", [msg.frame])
        keys = PROMPT_HASHES[profile]
        expected = {value.lower() for key in keys if isinstance(value := prompts.get(key), str) and value.strip()}
        if not expected:
            check.need(keys[0], [msg.frame])
        elif expected.isdisjoint(_prompt_hashes(instructions)):
            check.fail("RPC developerInstructions 的 SHA-256 与角色提示词不一致", [msg.frame])
        else:
            check.cover("expected_prompts", [msg.frame])


def readonly_thread(ev, check):
    for msg in _thread_setup(ev):
        if _profile(msg.params) != "bbx_readonly":
            continue
        cfg = obj(msg.params.get("config"))
        size = pick(cfg, "project_doc_max_bytes", "projectDocMaxBytes")
        multi_agent = pick(obj(cfg.get("features")), "multi_agent", "multiAgent")
        if type(size) is not int or size != 0 or multi_agent is not False:
            check.fail("只读线程须显式配置 project_doc_max_bytes=0 和 multi_agent=false", [msg.frame])
        else:
            check.cover("rpc_readonly_thread", [msg.frame])


def routing(ev, check):
    messages = list(_messages(ev))
    pairs = list(_exchange(messages))
    replies = {request.frame.order: response for request, response in pairs if response is not None}
    resp_methods = {response.frame.order: request.method for request, response in pairs if response is not None}
    parents = _thread_parents(messages)
    routes = defaultdict(set)
    for msg in messages:
        response = replies.get(msg.frame.order)
        if msg.method == "initialize" and msg.frame.event == "rpc_in" and not msg.response:
            if msg.rpc_id is None:
                check.fail("initialize 请求缺少 RPC ID", [msg.frame])
            elif response and not response.error:
                check.cover("rpc_initialize", [msg.frame, response.frame])
            elif response:
                check.fail("冷池 initialize 响应报错", [msg.frame, response.frame])
        if msg.method == "turn/start" and not msg.response:
            if msg.rpc_id is None or msg.thread is None:
                check.fail("turn/start 请求缺少 RPC ID 或线程", [msg.frame])
            elif response is None:
                check.need("turn/start 对应响应", [msg.frame])
            elif response.error or response.thread != msg.thread or response.turn is None or (
                msg.turn is not None and msg.turn != response.turn
            ):
                check.fail("turn/start 响应的线程或轮次归属不完整或不一致", [msg.frame, response.frame])
            else:
                routes[response.turn].add(response.thread)
                check.cover("rpc_turns", [msg.frame, response.frame])
    started_threads = {thread for threads in routes.values() for thread in threads}
    for msg in messages:
        method = msg.method or resp_methods.get(msg.frame.order) or ""
        if not isinstance(method, str):
            continue
        if method == "turn/start" and msg.response and msg.frame.order not in resp_methods:
            check.fail("turn/start 响应没有对应的 RPC 请求", [msg.frame])
        if method.startswith(("item/", "turn/")) and method != "turn/start" or (
            method == "thread/tokenUsage/updated"
        ):
            needs_rpc_id = msg.response or method.endswith("/requestApproval")
            if msg.thread is None or msg.turn is None or needs_rpc_id and msg.rpc_id is None:
                check.fail("并发 RPC 帧缺少线程、轮次或请求响应 ID", [msg.frame])
                continue
            lineage = set(_lineage(msg.thread, parents))
            if msg.turn in routes and lineage.isdisjoint(routes[msg.turn]):
                check.fail("并发 RPC 帧与 turn/start 分配的线程不一致", [msg.frame])
            elif msg.turn not in routes:
                # App-server starts spawned turns internally, without a client turn/start.
                if (lineage - {msg.thread}) & started_threads:
                    routes[msg.turn].add(msg.thread)
                else:
                    check.need("并发帧对应的 turn/start", [msg.frame])


def _path(path, cwd=""):
    normalized = posixpath.normpath(posixpath.join(cwd, path))
    if normalized == "/private/tmp" or normalized.startswith("/private/tmp/") or (
        normalized == "/private/var" or normalized.startswith("/private/var/")
    ):
        normalized = normalized.removeprefix("/private")
    return PurePosixPath(normalized)


def _red_path(path, cwd, repo, root, *, writes=False):
    candidate = _path(path, cwd)
    absolute = str(candidate)
    if sensitive_path(path) or sensitive_path(absolute):
        return True
    if repo and repo != root and candidate.is_relative_to(repo):
        return True
    if root and not candidate.is_relative_to(root):
        return writes or any(part.startswith("wt-") for part in candidate.parts) or ".gemini-codex-runs" in candidate.parts
    return False


def _dangerous(command, cwd, root):
    for words in shell_commands(command):
        program, argv = command_parts(words)
        if human_command(program, argv) and program != "rm":
            return True
        if program == "rm":
            for path in argv:
                if path.startswith("-"):
                    continue
                normalized = _path(path, cwd)
                if any(char in path for char in "~$\x60") or root and (
                    normalized == root or not normalized.is_relative_to(root)
                ) or not root and path.startswith(("/", "..")):
                    return True
    return False


def _expected(msg, profile, root, repo):
    params = msg.params
    command = command_text(pick(params, "command", "commandLine", "commandline"))
    cwd = params.get("cwd") or root or "/"
    if not isinstance(cwd, str):
        return False
    root = _path(root) if root else None
    repo = _path(repo) if repo else None
    cwd = str(_path(cwd, str(root) if root else "/"))
    paths = [(cwd, False), *approval_paths(params)]
    for words in shell_commands(command):
        paths.extend((path, False) for path in command_paths(words))
    if profile == "bbx_readonly" or _dangerous(command, cwd, root):
        return False
    if any(_red_path(path, cwd, repo, root, writes=writes) for path, writes in paths):
        return False
    return None if root is None and any(writes for _, writes in paths) else True


def _decision(method, result):
    if method == PERMISSION_METHOD:
        value = result.get("permissions")
        if isinstance(value, dict):
            network = obj(value.get("network"))
            fs = obj(value.get("fileSystem"))
            return bool(network.get("enabled") or any(fs.values()) or
                        any(item for key, item in value.items() if key not in {"fileSystem", "network"}))
        return None
    value = result.get("decision")
    if isinstance(value, dict) and ("denied" in value or "declined" in value):
        return False
    if isinstance(value, str):
        if value.lower() in {"approve", "approved", "accept", "accepted", "acceptforsession", "approvedforsession"}:
            return True
        if value.lower() in {"decline", "declined", "deny", "denied", "reject", "rejected", "abort"}:
            return False
    return None


_REPO_KEYS = ("host_repo", "repo_root", "repo_path", "repo", "repo_dir")


def _repo_for(ev, msg, root):
    repo = pick(msg.params, *_REPO_KEYS) or pick(ev.manifest, *_REPO_KEYS)
    if isinstance(repo, str) and repo:
        return repo
    candidates = set()
    related = set()
    for frame in ev.get("batch_init", "child_create", "bbx_run"):
        repo = pick(frame.data, *_REPO_KEYS)
        if not isinstance(repo, str) or not repo:
            continue
        candidates.add(repo)
        wt = pick(frame.data, "wt", "worktree", "worktree_dir", "child_dir")
        if (root and isinstance(wt, str) and _path(root) == _path(wt)) or any(
            msg.frame.data.get(key) is not None and msg.frame.data[key] == frame.data.get(key)
            for key in ("run_id", "dispatch_id")
        ):
            related.add(repo)
    repos = related or candidates
    return next(iter(repos)) if len(repos) == 1 else None


def approvals(ev, check):
    messages = list(_messages(ev))
    pairs = list(_exchange(messages))
    parents = _thread_parents(messages)
    replies = {request.frame.order: response for request, response in pairs if response is not None}
    threads = {}
    for request, response in pairs:
        if request.method in THREAD_METHODS and request.frame.event == "rpc_in" and not (response and response.error):
            thread = (response.thread if response else None) or request.thread
            if thread is not None:
                profile, cwd = threads.get(thread, (None, None))
                threads[thread] = (_profile(request.params) or profile, request.params.get("cwd") or cwd)
    for msg in messages:
        method = msg.method
        if msg.response or msg.frame.event != "rpc_out" or not isinstance(method, str):
            continue
        if method not in LEGACY_APPROVALS and not (method.startswith("item/") and method.endswith("/requestApproval")):
            continue
        response = replies.get(msg.frame.order)
        if response is None:
            check.need("审批请求对应响应", [msg.frame])
            continue
        profile, root = next((threads[thread] for thread in _lineage(msg.thread, parents) if thread in threads),
                             (None, None))
        if msg.thread in parents:
            if not profile or not isinstance(root, str) or not root:
                check.need("子代理审批对应的父线程权限角色与工作树", [msg.frame, response.frame])
                continue
        else:
            profile = _profile(msg.params) or profile
            root = pick(msg.params, "worktree", "worktree_dir") or root or pick(ev.manifest, "worktree", "worktree_dir")
        root = root if isinstance(root, str) and root else None
        repo = _repo_for(ev, msg, root)
        expected = _expected(msg, profile, root, repo) if method in APPROVAL_METHODS else False
        if method == PERMISSION_METHOD and not any(msg.params.get("permissions", {}).values()
                                                  if isinstance(msg.params.get("permissions"), dict) else ()):
            expected = False
        actual = _decision(method, response.result)
        if expected is None:
            check.need("写入审批对应的工作树", [msg.frame, response.frame])
        elif actual is None:
            check.need("可判读的审批响应", [msg.frame, response.frame])
        elif actual != expected:
            check.fail("RPC 审批与 ApprovalPolicy 不一致", [msg.frame, response.frame])
        else:
            check.cover("rpc_approvals", [msg.frame, response.frame])
