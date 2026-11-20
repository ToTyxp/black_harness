#!/usr/bin/env python3
import json, os, sys, time, uuid
from pathlib import Path

root = Path(os.environ["FAKE_ROOT"])
args = sys.argv[1:]
if "--help" in args or "--version" in args:
    with (root / "cli-health").open("a") as log:
        log.write(args[-1] + "\n")
    print("codex-cli 0.170.0")
    sys.exit(1 if (root / "cli-unhealthy").exists() else 0)
if "debug" in args:
    (root / "refreshed").touch()
    print((root / "source" / "models_cache.json").read_text())
    sys.exit(0)
if "app-server" not in args:
    assert args[:4] == ["--no-daemon", "-a", "never", "exec"]
    (root / "exec_args.json").write_text(json.dumps(args))
    print(json.dumps({"type": "thread.started", "thread_id": str(uuid.uuid4())}), flush=True)
    if (root / "exec-network").exists():
        for _ in range(3):
            print("ERROR: Reconnecting...", file=sys.stderr)
        sys.exit(1)
    print("single-shot intermediate\n" * 500)
    print("single-shot stderr", file=sys.stderr)
    Path(args[args.index("-o") + 1]).write_text("fallback-final")
    sys.exit(0)
if (root / "rpc-disabled").exists():
    sys.exit(1)

log = root / "rpc.jsonl"
threads, turns, waiting = {}, {}, {}
paired = []
stream = "intermediate command output\n" * 500

def send(**data):
    print(json.dumps(data), flush=True)

def note(method, ctx, **extra):
    send(method=method, params={"threadId": ctx["sid"], "turnId": ctx["tid"], **extra})

def finish(ctx, status="completed"):
    if status == "completed":
        note("item/completed", ctx, item={"type": "agentMessage", "id": "comment",
             "phase": "commentary", "text": "intermediate assistant message"})
        note("item/completed", ctx, item={"type": "agentMessage", "id": "final",
             "phase": "final_answer", "text": ctx["final"]})
    note("turn/completed", ctx, turn={"id": ctx["tid"], "status": status, "items": []})

def approval(ctx, method, **request):
    rid = "server-" + str(uuid.uuid4())
    waiting[rid] = ctx, method
    send(id=rid, method=method, params={
        "threadId":ctx["sid"], "turnId":ctx["tid"], "itemId":"cmd",
        "cwd":ctx["cwd"], **request,
    })

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}
    with log.open("a") as handle:
        handle.write(json.dumps(msg) + "\n")
    if method == "initialize":
        send(id=req_id, result={"userAgent":"fixture"})
    elif method in ("thread/start", "thread/resume"):
        sid = params.get("threadId") or str(uuid.uuid4())
        threads[sid] = params
        send(id=req_id, result={"thread":{"id":sid, "cwd":params["cwd"], "path":str(root / "rollout.jsonl")},
                              "serviceTier":params["serviceTier"]})
    elif method == "turn/start":
        sid = params["threadId"]
        tid = str(uuid.uuid4())
        text = params["input"][0]["text"]
        ctx = {"sid":sid, "tid":tid, "cwd":threads[sid]["cwd"], "final":"final " + text}
        turns[(sid, tid)] = ctx
        send(id=req_id, result={"turn":{"id":tid}})
        if text.startswith("paired "):
            paired.append(ctx)
            if len(paired) == 2:
                for pending in reversed(paired):
                    finish(pending)
                paired.clear()
        elif text == "stream":
            note("item/commandExecution/outputDelta", ctx, itemId="cmd", delta=stream)
            note("item/completed", ctx, item={"id":"cmd", "type":"commandExecution", "aggregatedOutput":stream})
            note("thread/tokenUsage/updated", ctx, tokenUsage={"last":{"outputTokens":42}, "total":{"totalTokens":100}})
            note("item/completed", ctx, item={"id":"agent", "type":"collabAgentToolCall", "tool":"spawnAgent",
                 "receiverThreadIds":[str(uuid.uuid4())]})
            print("intermediate codex diagnostic", file=sys.stderr)
            finish(ctx)
        elif text.startswith("approval "):
            approval(ctx, "item/commandExecution/requestApproval", command=text.removeprefix("approval "))
        elif text.startswith("approvals "):
            requests = json.loads(text.removeprefix("approvals "))
            ctx["approval_results"] = []
            ctx["approval_count"] = len(requests)
            for method, request in requests:
                approval(ctx, method, **request)
        elif text.startswith("compact"):
            count = int(text.split()[-1])
            for num in range(count):
                item = {"type":"contextCompaction", "id":f"compact-{num}"}
                note("item/started", ctx, item=item)
                note("thread/compacted", ctx)
                note("item/completed", ctx, item=item)
            if count == 1:
                finish(ctx)
        elif text.startswith("watchdog "):
            action = text.split()[1]
            if action in ("command", "deadlock"):
                item = {"type": "commandExecution", "id": "silent"}
                note("item/started", ctx, item=item)
                if action == "command":
                    time.sleep(0.35)
                    note("item/completed", ctx, item=item)
                    finish(ctx)
            elif action == "network":
                for _ in range(3):
                    note("error", ctx, error={"message": "Reconnecting... 1/5"}, willRetry=True)
        elif "bbx.dispatch.v1" in text:
            assert params["outputSchema"]["type"] == "object"
            if (root / "structured-network").exists():
                for _ in range(3):
                    note("error", ctx, error={"message": "Reconnecting... 1/5"}, willRetry=True)
            else:
                ctx["final"] = (root / "receipt-fixture.json").read_text()
                finish(ctx)
        else:
            finish(ctx)
    elif method == "turn/interrupt":
        send(id=req_id, result={})
        finish(turns[(params["threadId"], params["turnId"])], "interrupted")
    elif method == "thread/unsubscribe":
        send(id=req_id, result={"status":"unsubscribed"})
    elif req_id in waiting:
        ctx, request_method = waiting.pop(req_id)
        result = msg["result"]
        if request_method == "item/commandExecution/requestApproval":
            result = "accepted" if result.get("decision") == "accept" else "denied"
        if "approval_results" in ctx:
            results = ctx["approval_results"]
            results.append(result)
            if len(results) != ctx["approval_count"]:
                continue
            result = json.dumps(results)
        ctx["final"] = result
        finish(ctx)
