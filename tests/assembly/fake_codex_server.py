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
    subprocess.run([str(git_wrapper), *args], cwd=cwd, check=True, capture_output=True)


def handle_turn(tid, turn_id, cwd, prompt_text):
    try:
        b_match = re.search(r"BARRIER=(\S+)", prompt_text)
        if b_match:
            bdir = Path(b_match.group(1).rstrip('",'))
            (bdir / f"entered-{tid}").write_text("1", encoding="utf-8")
            deadline = time.monotonic() + 8.0
            while len(list(bdir.glob("entered-*"))) < 2 and time.monotonic() < deadline:
                time.sleep(0.03)

        t_match = re.search(r"SLICE_TARGET=(\S+)", prompt_text)
        if t_match:
            rel = t_match.group(1).rstrip('",')
            target = cwd / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"delivered {rel}\n", encoding="utf-8")
            git_wrapper = cwd / ".task-tmp" / "bbx-step-git"
            slice_id = subprocess.check_output(
                [str(git_wrapper), "config", "--local", "--get", "bbx.sliceId"],
                cwd=str(cwd),
                text=True,
            ).strip()
            step_git(str(cwd), "add", rel)
            msg_body = (
                f"feat({slice_id}): deliver {rel}\n\n"
                f"Intent: Deliver {rel} for assembly smoke test.\n"
                f"Approach: Write {rel} inside isolated worker clone.\n"
                f"Verify: unittest smoke check\n"
            )
            step_git(str(cwd), "commit", "-m", msg_body)
            out_text = json.dumps({
                "state": "completed",
                "summary": f"Delivered {rel}",
                "assumptions": [],
            })
        elif "COW_MUTATE_PROBE" in prompt_text:
            (cwd / "cow_probe.txt").write_text("mutated-in-cow\n", encoding="utf-8")
            out_text = "COW_OK"
        else:
            out_text = "READONLY_EXEC_OK"

        send({
            "method": "thread/tokenUsage/updated",
            "params": {
                "threadId": tid,
                "turnId": turn_id,
                "tokenUsage": {
                    "last": {
                        "inputTokens": 1000,
                        "cachedInputTokens": 800,
                        "outputTokens": 120,
                    }
                },
            },
        })
        send({
            "method": "item/completed",
            "params": {
                "threadId": tid,
                "turnId": turn_id,
                "item": {"type": "agentMessage", "id": "msg-1", "text": out_text},
            },
        })
        send({
            "method": "turn/completed",
            "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}},
        })
    except Exception as exc:
        send({
            "method": "turn/completed",
            "params": {
                "threadId": tid,
                "turn": {"id": turn_id, "status": "failed", "error": {"message": str(exc)}},
            },
        })


def run_app_server():
    threads = {}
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
        elif method in ("thread/start", "thread/resume"):
            seq += 1
            tid = params.get("threadId") or f"00000000-0000-4000-8000-{seq:012d}"
            threads[tid] = {"cwd": params.get("cwd") or os.getcwd()}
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
            threading.Thread(
                target=handle_turn,
                args=(tid, turn_id, cwd, prompt_text),
                daemon=True,
            ).start()


if __name__ == "__main__":
    if "app-server" in sys.argv:
        run_app_server()
    else:
        sys.exit(0)
