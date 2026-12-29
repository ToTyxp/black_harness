#!/usr/bin/env python3
"""Shared fake Codex JSON-RPC server and assembly smoke scenarios."""

from itertools import count
import json
import os
from pathlib import Path
import re
import sys
import threading
import time


class FakeCodex:
    def __init__(self, emit):
        self.emit = emit
        self.ids = count(1)
        self.handlers = {
            "initialize": self.initialize,
            "model/list": self.model_list,
            "thread/start": self.open_thread,
            "thread/resume": self.open_thread,
            "thread/turns/list": self.turn_list,
            "thread/backgroundTerminals/clean": self.clean,
            "thread/unsubscribe": self.unsubscribe,
            "turn/start": self.start_turn,
            "turn/interrupt": self.interrupt,
        }

    def dispatch(self, message):
        method, request_id = message.get("method"), message.get("id")
        if method is None:
            self.receive_reply(request_id, message)
        elif handler := self.handlers.get(method):
            handler(method, request_id, message.get("params") or {})
        elif request_id is not None:
            self.unknown_method(method, request_id, {})

    def send(self, **message):
        self.emit(message)

    def reply(self, request_id, result=None):
        self.send(id=request_id, result={} if result is None else result)

    def notice(self, method, **params):
        self.send(method=method, params=params)

    def unknown_method(self, method, request_id, params):
        self.send(id=request_id, error={"code": -32601, "message": "Unknown method"})

    model_list = unknown_method

    def initialize(self, method, request_id, params):
        self.reply(request_id, {
            "userAgent": "fake-codex/0.177.3", "codexHome": os.environ.get("CODEX_HOME", "/fake-codex"),
            "platformFamily": "unix", "platformOs": "macos" if sys.platform == "darwin" else sys.platform,
        })

    def interrupt(self, method, request_id, params):
        self.reply(request_id)

    def turn_list(self, method, request_id, params):
        self.reply(request_id, {"data": [], "nextCursor": None})

    def clean(self, method, request_id, params):
        self.reply(request_id)

    def unsubscribe(self, method, request_id, params):
        self.reply(request_id, {"status": "unsubscribed"})

    def open_thread(self, method, request_id, params):
        raise NotImplementedError

    def start_turn(self, method, request_id, params):
        raise NotImplementedError

    def receive_reply(self, request_id, message):
        pass


def serve_stdio(server, *args):
    lock = threading.Lock()

    def emit(message):
        with lock:
            print(json.dumps(message), flush=True)

    peer = server(emit, *args)
    for line in sys.stdin:
        if line.strip():
            peer.dispatch(json.loads(line))


def worker_receipt(prompt, intent):
    target = re.search(r"SLICE_TARGET=(\S+)", intent)
    shared = re.search(r"SLICE_EDIT=([^\s:]+):(\d+):([\w-]+)", intent)
    receipt = dict(state="blocked", summary="No target specified", assumptions=[], edits=[], reads=[])
    if not (target or shared):
        return receipt
    path = (shared or target).group(1)
    first = prompt["round_id"] == "r1"
    if first and "BLOCK_FIRST" in intent:
        return dict(receipt, summary="Missing verifier")
    context = {block["path"]: block for block in prompt["context"]}
    start_line = end_line = None
    if shared:
        op = "edit"
        line, value = int(shared[2]), shared[3]
        start_line = end_line = line
        if "rebase_conflicts" in prompt:
            conflict, = prompt["rebase_conflicts"]
            if conflict["path"] != path or conflict["candidate"].splitlines()[line - 1] != value:
                raise ValueError("Unexpected conflict candidate")
            current = conflict["target"].splitlines()[line - 1]
            new = f"{current}+{value}\n"
        elif path not in context:
            read = dict(path=path, start_line=line, end_line=line)
            return dict(receipt, state="need_context", reads=[read], summary="Read shared line")
        else:
            new = value + "\n"
    else:
        op = "create"
        if path in context:
            block = context[path]
            if not block["line_count"] or (block["start_line"] == 1 and block["end_line"] == block["line_count"]):
                op = "replace"
            else:
                op = "edit"
                start_line, end_line = block["start_line"], block["end_line"]
        new = "unverified\n" if first and "HEAL_VERIFY" in intent else f"delivered {path}\n"
        if path.endswith(".py"):
            new = "# " + new
    edit = dict(op=op, path=path, old=None, new=new, from_path=None,
                start_line=start_line, end_line=end_line)
    return dict(receipt, state="completed", summary=f"Delivered {path}", edits=[edit])


def handle_turn(notice, tid, turn_id, cwd, prompt_text, prompt, instructions, multi_agent, interrupted):
    def item_completed(item):
        notice("item/completed", threadId=tid, turnId=turn_id, item=item, completedAtMs=time.time_ns() // 1_000_000)

    def complete(status, error=None):
        turn = {"id": turn_id, "status": status, "items": []}
        if error:
            turn["error"] = {"message": error}
        notice("turn/completed", threadId=tid, turn=turn)

    try:
        if hold := re.search(r"HOLD=([^\s\",]+)", prompt_text):
            directory = Path(hold.group(1))
            (directory / f"ready-{tid}").touch()
            deadline = time.monotonic() + 25
            while not (directory / "release").exists():
                if (directory / "crash").exists():
                    os._exit(75)
                if interrupted.wait(0.02):
                    complete("interrupted")
                    return
                if time.monotonic() >= deadline:
                    complete("failed", "Release timed out")
                    return

        if "REPEATED_FAILURES" in prompt_text:
            for index in range(4):
                item_completed({
                    "type": "commandExecution",
                    "id": f"cmd-{index}",
                    "command": "false",
                    "commandActions": [],
                    "status": "failed",
                    "cwd": str(cwd),
                    "exitCode": 1,
                })
            if not interrupted.wait(2):
                complete("failed", "Repeated command failure")
            return

        b_match = re.search(r"BARRIER=(\S+)", prompt_text)
        if b_match:
            bdir = Path(b_match.group(1).rstrip('",'))
            (bdir / f"entered-{tid}").write_text("1", encoding="utf-8")
            deadline = time.monotonic() + 8.0
            while len(list(bdir.glob("entered-*"))) < 2 and time.monotonic() < deadline:
                time.sleep(0.03)

        if isinstance(prompt, dict) and "round_id" in prompt and "slice_id" in prompt:
            out_text = json.dumps(worker_receipt(prompt, prompt_text))
        elif "ALIGNED_REVIEW" in prompt_text:
            out_text = json.dumps({
                "verdict": "PASS", "intent_aligned": True, "problem_summary": "Aligned review.",
                "issues": [], "assumptions": [], "open_items": [],
            })
        elif "COW_MUTATE_PROBE" in prompt_text:
            (cwd / "cow_probe.txt").write_text("mutated-in-cow\n", encoding="utf-8")
            out_text = "COW_OK"
        else:
            out_text = "READONLY_EXEC_OK"

        if "ECHO_INSTRUCTIONS" in prompt_text:
            out_text = instructions

        if multi_agent:
            item_completed({
                "type": "collabAgentToolCall",
                "id": "spawn-1",
                "tool": "spawnAgent",
                "senderThreadId": tid,
                "agentsStates": {},
                "status": "completed",
                "receiverThreadIds": [f"{tid}-child"],
            })
            notice("turn/completed", threadId=f"{tid}-child",
                   turn={"id": f"{turn_id}-child", "status": "completed", "items": []})
        if "METERED" in prompt_text:
            usage = {"inputTokens": 100, "cachedInputTokens": 75, "outputTokens": 20,
                     "reasoningOutputTokens": 0, "totalTokens": 120}
            notice("thread/tokenUsage/updated", threadId=tid, turnId=turn_id, tokenUsage={"last": usage, "total": usage})
        item_completed({"type": "agentMessage", "id": "msg-1", "text": out_text})
        if "SCHEMA_ITEMS" in prompt_text:
            item_completed({"type": "fileChange", "id": "edit", "status": "completed",
                            "changes": [{"path": "example", "kind": {"type": "update"}, "diff": "+line"}]})
            item_completed({"type": "agentMessage", "id": "side", "text": "background", "delivery": "async"})
        complete("completed")
    except Exception as exc:
        complete("failed", str(exc))


def thread_settings(params):
    if (params["approvalPolicy"] != "on-request" or params["approvalsReviewer"] != "user"
            or "sandbox" in params or "permissions" in params):
        raise ValueError("Expected thread-level permissions and user approvals")
    cwd = params["cwd"]
    config = params["config"]
    profile = config["default_permissions"]
    if not isinstance(profile, str) or not profile.strip():
        raise ValueError("Missing permission profile")
    permissions = config["permissions"][profile]
    fs = permissions["filesystem"]
    shell = config["shell_environment_policy"]
    env = shell["set"]
    if (fs[":root"] != "read" or permissions["network"]["enabled"] is not False
            or shell["inherit"] != "core" or env["GIT_OPTIONAL_LOCKS"] != "0"):
        raise ValueError("Invalid thread permissions or shell environment")
    roots = [path for path, access in fs.items() if access == "write" and path != cwd]
    sandbox = {"type": "readOnly", "networkAccess": False}
    if fs.get(cwd) == "write":
        tmp = env["TMPDIR"]
        if tmp not in roots or not Path(tmp).is_absolute():
            raise ValueError("Expected a separate writable TMPDIR")
        sandbox.update(type="workspaceWrite", excludeSlashTmp=True, excludeTmpdirEnvVar=True,
                       writableRoots=roots)
    elif roots or "TMPDIR" in env:
        raise ValueError("Unexpected writable path in read-only thread")
    return {
        "cwd": cwd, "sandbox": sandbox, "activePermissionProfile": {"id": profile, "extends": None},
        "approvalPolicy": params["approvalPolicy"], "approvalsReviewer": params["approvalsReviewer"],
    }


class AssemblyFakeCodex(FakeCodex):
    def __init__(self, emit):
        super().__init__(emit)
        self.threads = {}
        self.active = {}

    def open_thread(self, method, request_id, params):
        try:
            settings = thread_settings(params)
        except (KeyError, TypeError, ValueError) as exc:
            self.send(id=request_id, error={"code": -32602, "message": f"Invalid thread settings: {exc}"})
            return
        seq = next(self.ids)
        tid = params.get("threadId") or f"00000000-0000-4000-8000-{seq:012d}"
        self.threads[tid] = {
            **self.threads.get(tid, {}),
            "cwd": settings["cwd"],
            "instructions": params.get("developerInstructions", ""),
            "multi_agent": params.get("config", {}).get("features", {}).get("multi_agent", False),
        }
        now = int(time.time())
        provider = params.get("modelProvider") or "openai"
        self.reply(request_id, {
            "thread": {
                "id": tid, "sessionId": tid, "cwd": settings["cwd"], "cliVersion": "0.177.3",
                "createdAt": now, "updatedAt": now, "ephemeral": False, "modelProvider": provider,
                "preview": "", "projectId": None, "source": "appServer", "status": {"type": "idle"}, "turns": [],
            },
            "model": params.get("model") or "fake", "modelProvider": provider, **settings,
        })

    def start_turn(self, method, request_id, params):
        tid = params.get("threadId") or next(iter(self.threads))
        turn_id = f"turn-{next(self.ids)}"
        self.reply(request_id, {"turn": {"id": turn_id, "items": [], "status": "inProgress"}})
        thread = self.threads[tid]
        cwd = Path(thread["cwd"])
        prompt_items = params.get("input") or []
        prompt_text = " ".join(item.get("text", "") for item in prompt_items if isinstance(item, dict))
        try:
            prompt = json.loads(prompt_text)
        except ValueError:
            prompt = None
        if isinstance(prompt, dict) and "round_id" in prompt:
            thread["worker"] = prompt
            prompt_text = prompt.get("intent", "")
        elif isinstance(prompt, dict) and "context" in prompt and "worker" in thread:
            if prompt["base_sha"] != thread["worker"]["base_sha"]:
                raise ValueError("Supplement changed the frozen base")
            prompt = {**thread["worker"], **prompt}
            prompt_text = prompt["intent"]
        if trace := re.search(r"TRACE_START=(\S+)", prompt_text):
            with Path(trace[1]).open("a") as stream:
                print(params.get("effort"), params.get("serviceTier"), file=stream)
        thread["prompt"] = prompt_text
        if "TIER_RETRY" in prompt_text and params.get("serviceTier") == "ultrafast":
            self.notice("turn/completed", threadId=tid, turn={
                "id": turn_id, "status": "failed", "items": [],
                "error": {"message": "Requested service tier ultrafast is not available for this model"},
            })
            return
        interrupted = self.active[tid] = threading.Event()
        threading.Thread(
            target=handle_turn,
            args=(self.notice, tid, turn_id, cwd, prompt_text, prompt, thread["instructions"],
                  thread["multi_agent"], interrupted),
            daemon=True,
        ).start()

    def interrupt(self, method, request_id, params):
        prompt = self.threads.get(params.get("threadId"), {}).get("prompt", "")
        if "TIMEOUT_INTERRUPT" in prompt:
            return
        if "REJECT_INTERRUPT" in prompt:
            self.send(id=request_id, error={"code": -32000, "message": "Interrupt rejected"})
            return
        if interrupted := self.active.get(params.get("threadId")):
            interrupted.set()
        self.reply(request_id)

    def unsubscribe(self, method, request_id, params):
        self.active.pop(params.get("threadId"), None)
        super().unsubscribe(method, request_id, params)


if __name__ == "__main__" and "app-server" in sys.argv:
    serve_stdio(AssemblyFakeCodex)
