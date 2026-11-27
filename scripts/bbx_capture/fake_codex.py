#!/usr/bin/env python3
"""Offline Codex CLI fixture for pool tests and configurable rehearsals."""

import json
import os
from pathlib import Path
import signal
import sys
import time
import uuid

sys.dont_write_bytecode = True
if __package__:
    from .codex_args import CodexArgs
    from .fake_scenario import APPROVAL_METHODS, Scenario, embedded_task
else:
    from codex_args import CodexArgs
    from fake_scenario import APPROVAL_METHODS, Scenario, embedded_task

from bbx_pool_turn import watchdog_limits  # noqa: E402
from guards.defaults import DEFAULT_ASTRA_MODEL, DEFAULT_SOL_MODEL  # noqa: E402

COMMAND_APPROVAL = APPROVAL_METHODS["command"]
STREAM = "intermediate command output\n" * 500


def send(**message):
    print(json.dumps(message, ensure_ascii=False), flush=True)


def network_retries(event):
    if "retries" in event:
        return range(int(event["retries"]))
    return range(watchdog_limits()["max_consec_net_errs"])


class FakeServer:
    def __init__(self, root, scenario):
        self.root = root
        self.scenario = scenario
        self.threads = {}
        self.turns = {}
        self.waiting = {}
        self.paired = []

    def note(self, method, ctx, **extra):
        send(method=method, params={"threadId": ctx["sid"], "turnId": ctx["tid"], **extra})

    def finish(self, ctx, status="completed"):
        self.turns.pop((ctx["sid"], ctx["tid"]))
        if status == "completed":
            self.note("item/completed", ctx, item={
                "type": "agentMessage", "id": "comment",
                "phase": "commentary", "text": "intermediate assistant message",
            })
            self.note("item/completed", ctx, item={
                "type": "agentMessage", "id": "final", "phase": "final_answer", "text": ctx["final"],
            })
        self.note("turn/completed", ctx, turn={"id": ctx["tid"], "status": status, "items": []})

    def approval(self, ctx, method, **request):
        rid = "server-" + str(uuid.uuid4())
        self.waiting[rid] = ctx, method
        send(id=rid, method=method, params={
            "threadId": ctx["sid"], "turnId": ctx["tid"], "itemId": "cmd", "cwd": ctx["cwd"], **request,
        })

    def compactions(self, ctx, count):
        previous = ctx.get("compactions", 0)
        for number in range(previous, previous + count):
            item = {"type": "contextCompaction", "id": f"compact-{number}"}
            self.note("item/started", ctx, item=item)
            self.note("thread/compacted", ctx)
            self.note("item/completed", ctx, item=item)
        ctx["compactions"] = previous + count

    def retry(self, ctx, retries):
        for _ in retries:
            self.note("error", ctx, error={"message": "Reconnecting... 1/5"}, willRetry=True)

    def drive_scenario(self, ctx):
        turn = ctx["scenario"]
        while turn.events:
            event = turn.events.popleft()
            kind = event["type"]
            if kind in {"commit", "review_write"}:
                turn.change_files(event)
            elif kind == "approval":
                approval_kind = event.get("kind", "command")
                request = dict(event.get("params", {}))
                if approval_kind == "command":
                    request.setdefault("command", event.get("command", "pwd"))
                self.approval(ctx, APPROVAL_METHODS[approval_kind], **request)
                return
            elif kind == "disconnect":
                raise SystemExit(75)
            elif kind == "network_error":
                self.retry(ctx, network_retries(event))
                return
            elif kind == "compact":
                self.compactions(ctx, int(event.get("count", 2)))
                if event.get("wait_interrupt") is True:
                    return
            else:
                raise ValueError(f"Unknown scenario event: {kind}")
        ctx["final"] = turn.final()
        self.finish(ctx)

    def legacy_turn(self, ctx, prompt, params):
        if prompt.startswith("paired "):
            self.paired.append(ctx)
            if len(self.paired) == 2:
                for pending in reversed(self.paired):
                    self.finish(pending)
                self.paired.clear()
        elif prompt == "stream":
            self.note("item/commandExecution/outputDelta", ctx, itemId="cmd", delta=STREAM)
            self.note("item/completed", ctx, item={
                "id": "cmd", "type": "commandExecution", "aggregatedOutput": STREAM,
            })
            self.note("thread/tokenUsage/updated", ctx, tokenUsage={
                "last": {"outputTokens": 42}, "total": {"totalTokens": 100},
            })
            self.note("item/completed", ctx, item={
                "id": "agent", "type": "collabAgentToolCall", "tool": "spawnAgent",
                "receiverThreadIds": [str(uuid.uuid4())],
            })
            print("intermediate codex diagnostic", file=sys.stderr)
            self.finish(ctx)
        elif prompt.startswith("approval "):
            self.approval(ctx, COMMAND_APPROVAL, command=prompt.removeprefix("approval "))
        elif prompt.startswith("approvals "):
            requests = json.loads(prompt.removeprefix("approvals "))
            ctx["approval_results"] = []
            ctx["approval_count"] = len(requests)
            for method, request in requests:
                self.approval(ctx, method, **request)
        elif prompt.startswith("compact"):
            count = int(prompt.split()[-1])
            self.compactions(ctx, count)
            self.finish(ctx)
        elif prompt.startswith("watchdog "):
            action = prompt.split()[1]
            if action in ("command", "deadlock"):
                item = {"type": "commandExecution", "id": "silent"}
                self.note("item/started", ctx, item=item)
                if action == "command":
                    time.sleep(0.35)
                    self.note("item/completed", ctx, item=item)
                    self.finish(ctx)
            elif action == "network":
                self.retry(ctx, range(3))
        elif self.root and embedded_task(prompt):
            assert params["outputSchema"]["type"] == "object"
            if (self.root / "structured-network").exists():
                self.retry(ctx, range(3))
            else:
                ctx["final"] = (self.root / "receipt-fixture.json").read_text(encoding="utf-8")
                self.finish(ctx)
        else:
            self.finish(ctx)

    def approval_response(self, msg):
        ctx, method = self.waiting.pop(msg["id"])
        result = msg["result"]
        if method == COMMAND_APPROVAL:
            result = "accepted" if result.get("decision") == "accept" else "denied"
        if "scenario" in ctx:
            ctx["scenario"].responses.append(result)
            self.drive_scenario(ctx)
        elif "approval_results" in ctx:
            results = ctx["approval_results"]
            results.append(result)
            if len(results) == ctx["approval_count"]:
                ctx["final"] = json.dumps(results)
                self.finish(ctx)
        else:
            ctx["final"] = result
            self.finish(ctx)

    def dispatch(self, msg):
        method = msg.get("method")
        request_id = msg.get("id")
        params = msg.get("params") or {}
        if method == "initialize":
            send(id=request_id, result={"userAgent": "fixture"})
        elif method in ("thread/start", "thread/resume"):
            sid = params.get("threadId") or str(uuid.uuid4())
            self.threads[sid] = params
            rollout = (self.root or Path.cwd()) / "rollout.jsonl"
            send(id=request_id, result={
                "thread": {"id": sid, "cwd": params.get("cwd", os.getcwd()), "path": str(rollout)},
                "serviceTier": params.get("serviceTier"),
            })
        elif method == "turn/start":
            sid = params["threadId"]
            tid = str(uuid.uuid4())
            prompt = params["input"][0]["text"]
            thread = self.threads[sid]
            ctx = {"sid": sid, "tid": tid, "cwd": thread.get("cwd", os.getcwd()), "final": "final " + prompt}
            self.turns[(sid, tid)] = ctx
            send(id=request_id, result={"turn": {"id": tid}})
            if self.scenario:
                ctx["scenario"] = self.scenario.next_turn(prompt, ctx["cwd"], thread.get("permissions") == "bbx_readonly")
                self.drive_scenario(ctx)
            else:
                self.legacy_turn(ctx, prompt, params)
        elif method == "turn/interrupt":
            send(id=request_id, result={})
            ctx = self.turns.get((params["threadId"], params["turnId"]))
            if ctx is None:
                return  # A terminal notification may already be in flight.
            self.waiting = {rid: entry for rid, entry in self.waiting.items() if entry[0] is not ctx}
            self.paired = [pending for pending in self.paired if pending is not ctx]
            self.finish(ctx, "interrupted")
        elif method == "thread/unsubscribe":
            self.threads.pop(params["threadId"], None)
            send(id=request_id, result={"status": "unsubscribed"})
        elif method is None and request_id in self.waiting:
            self.approval_response(msg)

    def run(self):
        for line in sys.stdin:
            message = json.loads(line)
            if self.root:
                with (self.root / "rpc.jsonl").open("a", encoding="utf-8") as log:
                    log.write(json.dumps(message) + "\n")
            self.dispatch(message)


def exec_scenario(cli, scenario, args):
    # Structured bridge prompts use stdin. Standalone rehearsals may supply a positional prompt.
    first_prompt = 2 if cli.positionals[:2] == ["exec", "resume"] else 1
    if cli.resume_id:
        first_prompt += 1
    positionals = cli.positionals[first_prompt:]
    prompt = positionals[-1] if positionals and positionals[-1] != "-" else sys.stdin.read()
    cwd = cli.value("--cd", "-C") or os.getcwd()
    readonly = 'default_permissions="bbx_readonly"' in args
    turn = scenario.next_turn(prompt, cwd, readonly)
    compactions = 0
    for event in turn.events:
        kind = event["type"]
        if kind in {"commit", "review_write"}:
            turn.change_files(event)
            if kind == "review_write":
                print("REVIEW_BLOCKED: read-only rehearsal changed its target", file=sys.stderr)
                return 78
        elif kind == "disconnect":
            return 75
        elif kind == "network_error":
            for _ in network_retries(event):
                print("ERROR: Reconnecting...", file=sys.stderr, flush=True)
            return 75
        elif kind == "compact":
            for _ in range(int(event.get("count", 2))):
                send(type="item.completed", item={"type": "context_compaction", "id": f"compact-{compactions}"})
                compactions += 1
            if event.get("wait_interrupt") is True:
                while True:
                    signal.pause()
        elif kind != "approval":
            raise ValueError(f"Unknown scenario event: {kind}")
    final = turn.final()
    if output := cli.value("-o", "--output-last-message"):
        Path(output).write_text(final, encoding="utf-8")
    send(type="item.completed", item={"id": "final", "type": "agent_message", "text": final})
    return 0


def exec_fallback(args, cli, root, scenario):
    if root and not scenario:
        assert args[:4] == ["--no-daemon", "-a", "never", "exec"]
        (root / "exec_args.json").write_text(json.dumps(args), encoding="utf-8")
    elif cli.command != "exec":
        print(f"Unknown fake Codex command: {cli.command}", file=sys.stderr)
        return 2
    sid = cli.resume_id
    send(type="thread.started", thread_id=sid or str(uuid.uuid4()))
    if scenario:
        return exec_scenario(cli, scenario, args)
    if root and (root / "exec-network").exists():
        for _ in range(3):
            print("ERROR: Reconnecting...", file=sys.stderr)
        return 1
    if not root and cli.positionals[-1:] == ["-"]:
        sys.stdin.buffer.read()
    print("single-shot intermediate\n" * 500)
    print("single-shot stderr", file=sys.stderr)
    if output := cli.value("-o", "--output-last-message"):
        Path(output).write_text("fallback-final", encoding="utf-8")
    return 0


def main(args):
    root = Path(os.environ["FAKE_ROOT"]) if os.environ.get("FAKE_ROOT") else None
    cli = CodexArgs(args)
    if cli.probe:
        if root:
            with (root / "cli-health").open("a", encoding="utf-8") as log:
                log.write(args[-1] + "\n")
        print("codex-cli 0.170.0")
        return int(bool(root and (root / "cli-unhealthy").exists()))
    if cli.is_debug_models:
        if root:
            (root / "refreshed").touch()
            print((root / "source" / "models_cache.json").read_text(encoding="utf-8"))
        else:
            send(models=[
                {"slug": DEFAULT_SOL_MODEL, "input_modalities": ["text"]},
                {"slug": DEFAULT_ASTRA_MODEL, "input_modalities": ["text"]},
            ])
        return 0
    scenario = Scenario.load()
    if cli.command == "app-server":
        if root and (root / "rpc-disabled").exists():
            return 1
        FakeServer(root, scenario).run()
        return 0
    return exec_fallback(args, cli, root, scenario)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
