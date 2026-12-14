#!/usr/bin/env python3
"""Shared fake Codex JSON-RPC server and assembly smoke scenarios."""

from itertools import count
import json
import os
from pathlib import Path
import re
import subprocess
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
        self.reply(request_id)

    unsubscribe = interrupt = initialize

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


def step_git(cwd, *args):
    git_wrapper = Path(cwd) / ".task-tmp" / "bbx-step-git"
    return subprocess.run([str(git_wrapper), *args], cwd=cwd, check=True, capture_output=True).stdout


def commit_file(cwd, rel, slice_id):
    step_git(cwd, "add", rel)
    step_git(
        cwd, "commit", "-m",
        f"feat({slice_id}): deliver {rel}\n\n"
        f"Intent: Deliver {rel} for the fixture.\n"
        f"Approach: Edit {rel} in the isolated worker clone.\n"
        "Verify: Run the fixture verifier.\n",
    )


def edit_shared_file(cwd, rel, line, value, rebase):
    target = cwd / rel
    if rebase:
        # Apply the original patch to the new base and resolve the one intentional conflict.
        try:
            step_git(cwd, "apply", "--3way", ".task-tmp/prior-slice.patch")
        except subprocess.CalledProcessError:
            base_line, slice_line = (
                step_git(cwd, "show", f":{stage}:{rel}").decode().splitlines()[line]
                for stage in (2, 3)
            )
            if slice_line != value:
                raise ValueError(f"Expected the exported patch to contain {value!r}")
            lines = step_git(cwd, "show", f":2:{rel}").decode().splitlines()
            lines[line] = f"{base_line}+{slice_line}"
        else:
            raise ValueError("Expected the exported patch to conflict")
    else:
        lines = target.read_text(encoding="utf-8").splitlines()
        lines[line] = value
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")


def handle_turn(notice, tid, turn_id, cwd, prompt_text, prompt, instructions, multi_agent, interrupted):
    def item_completed(item):
        notice("item/completed", threadId=tid, turnId=turn_id, item=item)

    def complete(status, error=None):
        turn = {"id": turn_id, "status": status}
        if error:
            turn["error"] = {"message": error}
        notice("turn/completed", threadId=tid, turn=turn)

    try:
        if "REPEATED_FAILURES" in prompt_text:
            for index in range(4):
                item_completed({
                    "type": "commandExecution",
                    "id": f"cmd-{index}",
                    "command": "false",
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

        target_match = re.search(r"SLICE_TARGET=([^\s\",]+)", prompt_text)
        edit_match = re.search(r"SLICE_EDIT=([^\s:\" ,]+):(\d+):([\w-]+)", prompt_text)
        if "NO_COMMITS" in prompt_text:
            out_text = json.dumps({
                "state": "completed", "summary": "No commit", "assumptions": [],
                "deliverables": [{"path": "missing.txt", "op": "add"}],
            })
        elif target_match or edit_match:
            state = "completed"
            op = "modify"
            if edit_match:
                rel, line, value = edit_match.groups()
                edit_shared_file(cwd, rel, int(line), value, ".task-tmp/prior-slice.patch" in prompt["note"])
                commit_file(cwd, rel, prompt["slice_id"])
            else:
                rel = target_match.group(1)
                target = cwd / rel
                op = "modify" if target.exists() else "add"
                target.parent.mkdir(parents=True, exist_ok=True)
                first = prompt["round_id"] == "r1"
                content = "unverified" if first and "HEAL_VERIFY" in prompt_text else f"delivered {rel}"
                target.write_text(f"{content}\n", encoding="utf-8")
                commit_file(cwd, rel, prompt["slice_id"])
                if first and "BLOCK_WITH_IGNORED_ARTIFACTS" in prompt_text:
                    for rel_artifact, contents in (
                        ("node_modules/pkg/a.js", "// dependency\n"),
                        ("node_modules/pkg/.gitignore", "*.js\n"),
                        ("packages/a/dist/out.js", "// build output\n"),
                    ):
                        artifact = cwd / rel_artifact
                        artifact.parent.mkdir(parents=True, exist_ok=True)
                        artifact.write_text(contents, encoding="utf-8")
                    state = "blocked"
            out_text = json.dumps({
                "state": state,
                "summary": ("verify_cmd ./missing-verifier failed because the executable is missing."
                            if state == "blocked" else f"Delivered {rel}"),
                "assumptions": [],
                "deliverables": [{"path": rel, "op": op}],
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
                "receiverThreadIds": [f"{tid}-child"],
            })
        item_completed({"type": "agentMessage", "id": "msg-1", "text": out_text})
        complete("completed")
    except Exception as exc:
        complete("failed", str(exc))


class AssemblyFakeCodex(FakeCodex):
    def __init__(self, emit):
        super().__init__(emit)
        self.threads = {}
        self.active = {}

    def initialize(self, method, request_id, params):
        self.reply(request_id, {"serverInfo": {"name": "fake-codex", "version": "10.0"}})

    def open_thread(self, method, request_id, params):
        seq = next(self.ids)
        tid = params.get("threadId") or f"00000000-0000-4000-8000-{seq:012d}"
        self.threads[tid] = {
            "cwd": params.get("cwd") or os.getcwd(),
            "instructions": params.get("developerInstructions", ""),
            "multi_agent": params.get("config", {}).get("features", {}).get("multi_agent", False),
        }
        self.reply(request_id, {"thread": {"id": tid}, "model": params.get("model") or "fake"})

    def start_turn(self, method, request_id, params):
        tid = params.get("threadId") or next(iter(self.threads))
        turn_id = f"turn-{next(self.ids)}"
        self.reply(request_id, {"turn": {"id": turn_id}})
        thread = self.threads[tid]
        cwd = Path(thread["cwd"])
        prompt_items = params.get("input") or []
        prompt_text = " ".join(item.get("text", "") for item in prompt_items if isinstance(item, dict))
        try:
            prompt = json.loads(prompt_text)
        except ValueError:
            prompt = None
        if isinstance(prompt, dict) and "round_id" in prompt and isinstance(prompt.get("intent"), str):
            prompt_text = prompt["intent"]
        if "TRACE_START" in prompt_text:
            with (cwd / ".task-tmp/starts").open("a") as stream:
                print(params.get("effort"), params.get("serviceTier"), file=stream)
        if "TIER_RETRY" in prompt_text and params.get("serviceTier") == "ultrafast":
            self.notice("turn/completed", threadId=tid, turn={
                "id": turn_id, "status": "failed",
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
        if interrupted := self.active.get(params.get("threadId")):
            interrupted.set()
        self.reply(request_id)

    def unsubscribe(self, method, request_id, params):
        self.active.pop(params.get("threadId"), None)
        self.reply(request_id)


if __name__ == "__main__" and "app-server" in sys.argv:
    serve_stdio(AssemblyFakeCodex)
