#!/usr/bin/env python3
"""Hermetic fake codex app-server for Tier-2 assembly smoke tests."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

SEND_LOCK = threading.Lock()


def send(msg):
    with SEND_LOCK:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()


def step_git(cwd, *args):
    git_wrapper = Path(cwd) / ".task-tmp" / "bbx-step-git"
    return subprocess.run([str(git_wrapper), *args], cwd=cwd, check=True, capture_output=True).stdout


def commit_file(cwd, rel):
    slice_id = step_git(cwd, "config", "--local", "--get", "bbx.sliceId").decode().strip()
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


def handle_turn(tid, turn_id, cwd, prompt_text, prompt, instructions, multi_agent, interrupted, race_barrier):
    def item_completed(item):
        send({"method": "item/completed", "params": {"threadId": tid, "turnId": turn_id, "item": item}})

    def complete(status, error=None):
        turn = {"id": turn_id, "status": status}
        if error:
            turn["error"] = {"message": error}
        send({"method": "turn/completed", "params": {"threadId": tid, "turn": turn}})

    try:
        if race_barrier is not None:
            race_barrier.wait()
            if not cwd.name.startswith(".race-1-") and interrupted.wait(5):
                return

        delay = re.search(r"TURN_DELAY=(\d+(?:\.\d+)?)", prompt_text)
        if delay and interrupted.wait(float(delay.group(1))):
            return

        if "REPEATED_FAILURES" in prompt_text:
            for index in range(4):
                command = f"false # attempt {index + 1}" if "LEGACY_REPLAY" in prompt_text else "false"
                item_completed({
                    "type": "commandExecution",
                    "id": f"cmd-{index}",
                    "command": command,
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
        if target_match or edit_match:
            state = "completed"
            if edit_match:
                rel, line, value = edit_match.groups()
                edit_shared_file(cwd, rel, int(line), value, ".task-tmp/prior-slice.patch" in prompt["note"])
                commit_file(cwd, rel)
            else:
                rel = target_match.group(1)
                target = cwd / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                scratch = cwd / "untracked-scratch"
                first = prompt["round_id"] == "r1"
                if "HEAL_DIRTY" in prompt_text and not first:
                    scratch.unlink()
                else:
                    content = "unverified" if first and "HEAL_VERIFY" in prompt_text else f"delivered {rel}"
                    target.write_text(f"{content}\n", encoding="utf-8")
                    commit_file(cwd, rel)
                    if first and "HEAL_DIRTY" in prompt_text:
                        scratch.touch()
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


def run_app_server():
    threads = {}
    active = {}
    races = {}
    seq = 0
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "initialize":
            send({"id": mid, "result": {"serverInfo": {"name": "fake-codex", "version": "10.0"}}})
        elif method == "model/list":
            send({"id": mid, "error": {"code": -32601, "message": "Unknown method"}})
        elif method in ("thread/start", "thread/resume"):
            seq += 1
            tid = params.get("threadId") or f"00000000-0000-4000-8000-{seq:012d}"
            threads[tid] = {
                "cwd": params.get("cwd") or os.getcwd(),
                "instructions": params.get("developerInstructions", ""),
                "multi_agent": params.get("config", {}).get("features", {}).get("multi_agent", False),
            }
            send({"id": mid, "result": {"thread": {"id": tid}}})
        elif method == "turn/start":
            seq += 1
            tid = params.get("threadId") or next(iter(threads))
            turn_id = f"turn-{seq}"
            send({"id": mid, "result": {"turn": {"id": turn_id}}})
            cwd = Path(threads[tid]["cwd"])
            prompt_items = params.get("input") or []
            prompt_text = " ".join(
                item.get("text", "") for item in prompt_items if isinstance(item, dict)
            )
            try:
                prompt = json.loads(prompt_text)
            except ValueError:
                prompt = None
            if isinstance(prompt, dict) and "round_id" in prompt and isinstance(prompt.get("intent"), str):
                prompt_text = prompt["intent"]
            interrupted = active[tid] = threading.Event()
            barrier = None
            if "RACE_WORKERS" in prompt_text and cwd.name.startswith(".race-"):
                workers = re.search(r"RACE_WORKERS=([23])", prompt_text)
                barrier = races.setdefault(cwd.parent, threading.Barrier(int(workers[1]) if workers else 3, timeout=8))
            threading.Thread(
                target=handle_turn,
                args=(tid, turn_id, cwd, prompt_text, prompt, threads[tid]["instructions"],
                      threads[tid]["multi_agent"], interrupted, barrier),
                daemon=True,
            ).start()
        elif method == "turn/interrupt":
            if interrupted := active.get(params.get("threadId")):
                interrupted.set()
            send({"id": mid, "result": {}})
        elif method == "thread/unsubscribe":
            active.pop(params.get("threadId"), None)
            send({"id": mid, "result": {}})


if __name__ == "__main__":
    if "app-server" in sys.argv:
        run_app_server()
    else:
        sys.exit(0)
