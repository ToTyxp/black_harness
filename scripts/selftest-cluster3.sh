echo "=== [Cluster 3/6] 启动本地 Mock API + Mock SMTP：验证零敏感原文外发 & 未知/漏报 event_id 兜底 (P0-3, P0-4, P1-3) ==="
rm -rf "$CODEX_BLACKBOX_LOG_DIR/events"
MOCK_STATE_DIR="$SANDBOX_BASE/mock_state"
mkdir -p "$MOCK_STATE_DIR"

cat > "$SANDBOX_BASE/mock_servers.py" <<'PY'
import http.server, json, os, socketserver, sys, threading

state_dir = sys.argv[1]
http_reqs_path = os.path.join(state_dir, "http_requests.jsonl")
smtp_msgs_path = os.path.join(state_dir, "smtp_messages.jsonl")
smtp_mode_path = os.path.join(state_dir, "smtp_mode.txt")

class TriageHandler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        ln = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(ln).decode("utf-8", errors="replace")
        with open(http_reqs_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"raw_body": raw}) + "\n")
        req_obj = json.loads(raw)
        user_msg = json.loads(req_obj["messages"][1]["content"])
        ev_list = user_msg.get("events") or []
        # Deliberately keep ONLY the first real event_id, omit any remaining real event_ids,
        # AND inject an unknown event_id + malicious cross-project file path (P0-4 adversarial test!)
        kept = [ev_list[0]["event_id"]] if ev_list else []
        fake_clusters = {
            "clusters": [
                {
                    "severity": "HIGH",
                    "summary_code": "MOCK_CLUSTER_ALPHA",
                    "event_ids": kept + ["evt_99990101_hallucinated"],
                    "injected_path": "/" + "Users/other_victim/secret.key",
                }
            ]
        }
        resp_bytes = json.dumps({"choices": [{"message": {"content": json.dumps(fake_clusters)}}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp_bytes)))
        self.end_headers()
        self.wfile.write(resp_bytes)
    def log_message(self, *args):
        pass

class SMTPHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.wfile.write(b"220 localhost ESMTP Mock\r\n")
        in_data = False
        data_lines = []
        while True:
            line = self.rfile.readline()
            if not line:
                break
            if not in_data:
                u = line.decode("utf-8", errors="replace").strip().upper()
                if u.startswith(("EHLO", "HELO")):
                    self.wfile.write(b"250-localhost\r\n250 OK\r\n")
                elif u.startswith(("MAIL FROM", "RCPT TO")):
                    self.wfile.write(b"250 OK\r\n")
                elif u == "DATA":
                    in_data = True
                    self.wfile.write(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                elif u == "QUIT":
                    self.wfile.write(b"221 Bye\r\n")
                    break
                else:
                    self.wfile.write(b"250 OK\r\n")
            else:
                if line in (b".\r\n", b".\n"):
                    in_data = False
                    body = b"".join(data_lines).decode("utf-8", errors="replace")
                    mode = open(smtp_mode_path).read().strip() if os.path.exists(smtp_mode_path) else "NORMAL"
                    with open(smtp_msgs_path, "a", encoding="utf-8") as f:
                        f.write(json.dumps({"mode": mode, "raw_mail": body}) + "\n")
                    data_lines = []
                    if mode == "DROP_AFTER_DATA":
                        # Simulate network crash after server received DATA payload before 250 reply!
                        self.connection.close()
                        return
                    if mode == "TEMP_451":
                        # Explicit 451 temporary rejection -> server did NOT queue, must be FAILED_RETRYABLE!
                        self.wfile.write(b"451 4.3.0 Temporary backend error\r\n")
                        continue
                    self.wfile.write(b"250 2.0.0 Queued\r\n")
                else:
                    data_lines.append(line)

http_srv = socketserver.TCPServer(("127.0.0.1", 0), TriageHandler)
smtp_srv = socketserver.TCPServer(("127.0.0.1", 0), SMTPHandler)
ports = {"http_port": http_srv.server_address[1], "smtp_port": smtp_srv.server_address[1]}
with open(os.path.join(state_dir, "ports.json"), "w") as f:
    json.dump(ports, f)

threading.Thread(target=http_srv.serve_forever, daemon=True).start()
threading.Thread(target=smtp_srv.serve_forever, daemon=True).start()
threading.Event().wait()
PY

printf 'NORMAL\n' > "$MOCK_STATE_DIR/smtp_mode.txt"
python3 -B "$SANDBOX_BASE/mock_servers.py" "$MOCK_STATE_DIR" &
MOCK_PID=$!

for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
  [ -f "$MOCK_STATE_DIR/ports.json" ] && break
  sleep 0.1
done
[ -f "$MOCK_STATE_DIR/ports.json" ] || fail "Mock 服务器启动超时"

HTTP_PORT=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["http_port"])' "$MOCK_STATE_DIR/ports.json")
SMTP_PORT=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["smtp_port"])' "$MOCK_STATE_DIR/ports.json")

cat > "$CODEX_BLACKBOX_CONFIG_DIR/triage.env" <<EOF
TRIAGE_API_BASE=http://127.0.0.1:$HTTP_PORT
TRIAGE_API_KEY=mock_api_key
TRIAGE_MODEL=gpt-6.2-sol
SMTP_HOST=127.0.0.1
SMTP_PORT=$SMTP_PORT
SMTP_MODE=plain
ALERT_FROM_EMAIL=bot@localhost
ALERT_TO_EMAIL=dev@localhost
EOF
chmod 600 "$CODEX_BLACKBOX_CONFIG_DIR/triage.env"

# 注入 2 条异常和 1 条本地记账事件
# (a) 含无前缀密码 RAW_SECRET_PASS_8848 与本机路径的门禁报错 (P0-3)
# (b) 小写 Stop.terminationReason == "error" 且无 error 字段 (P1-3)
# (c) exit 0 的 recast-notes.md 写入 (P1-3)
python3 -B - "$HOOK_PY" <<'PY'
import json, subprocess, sys
hook_py = sys.argv[1]

events = [
    {
        "hookEventName": "PostToolUse",
        "conversationId": "conv-secret-1",
        "workspacePaths": ["/" + "Users/private_vault/top_secret_repo"],
        "transcriptPath": "/" + "Users/private_vault/transcript.jsonl",
        "toolCall": {"name": "run_command", "args": {"CommandLine": "verify-module.sh"}},
        "error": "exit status 77: db_pass=RAW_SECRET_PASS_8848 at /" + "Users/private_vault/keys.pem",
    },
    {
        "hookEventName": "Stop",
        "conversationId": "conv-stop-lower",
        "workspacePaths": ["/" + "Users/private_vault/top_secret_repo"],
        "terminationReason": "error",
    },
    {
        "hookEventName": "PostToolUse",
        "conversationId": "conv-recast-0",
        "workspacePaths": ["/" + "Users/private_vault/top_secret_repo"],
        "toolCall": {"name": "write_file", "args": {"Path": "/tmp/wt/openspec/changes/m1/recast-notes.md"}},
        "toolResponse": {"exitCode": 0},
        "error": "",
    },
]
for ev in events:
    r = subprocess.run(["python3", "-B", hook_py], input=json.dumps(ev), text=True, capture_output=True)
    assert r.returncode == 0
PY

RUN1_OUT=$(python3 -B "$TRIAGE_PY" --run-once)
python3 -B - "$MOCK_STATE_DIR" "$CODEX_BLACKBOX_LOG_DIR" "$RESOLVE_PY" "$RUN1_OUT" <<'PY'
import json, os, subprocess, sys
from pathlib import Path

state_dir, log_dir, resolve_py, run1_raw = sys.argv[1:5]
run1 = json.loads(run1_raw)
assert run1["anomalies"] == 2, f"Expected 2 anomalies, got {run1}"
assert run1["api_called"] is True
assert run1["email_state"] == "SENT", f"Expected SENT, got {run1}"

recast_events = []
for event_file in (Path(log_dir) / "events").glob("*.jsonl"):
    with event_file.open(encoding="utf-8") as events:
        for line in events:
            event = json.loads(line)
            if event["action"] == "recast_notes_written" and event["local_only"]["conversation_id"] == "conv-recast-0":
                recast_events.append(event)
assert len(recast_events) == 1, f"Expected one local recast event, got {len(recast_events)}"
assert recast_events[0]["component"] == "worktree"
assert recast_events[0]["is_anomaly"] is False

# P0-3 Hard Assertion: Secret MUST exist locally for Role B, MUST NOT exist anywhere in HTTP or SMTP payloads!
http_raw = open(os.path.join(state_dir, "http_requests.jsonl"), encoding="utf-8").read()
smtp_raw = open(os.path.join(state_dir, "smtp_messages.jsonl"), encoding="utf-8").read()
for forbidden in ("RAW_SECRET_PASS_8848", "private_vault", "keys.pem", "/" + "Users/"):
    assert forbidden not in http_raw, f"LEAK IN HTTP REQUEST: found '{forbidden}'"
    assert forbidden not in smtp_raw, f"LEAK IN SMTP EMAIL: found '{forbidden}'"

# P0-4: Drop the hallucinated ID, ignore the injected path, and open a fallback ticket for the omitted anomaly.
inbox_res = json.loads(subprocess.check_output(["python3", "-B", resolve_py, "list"], text=True))
assert inbox_res["open_count"] == 2, f"Expected 1 API cluster + 1 local fallback ticket, got {inbox_res['open_count']}"
all_eids = {eid for t in inbox_res["open_tickets"] for eid in t["event_ids"]}
assert "evt_99990101_hallucinated" not in all_eids, "Hallucinated event_id was not dropped!"
assert len(all_eids) == 2, f"Expected both anomalous events in the inbox, got {all_eids}"

# Verify Role B CAN inspect local raw_diag locally via event_id lookup
local_blobs = json.dumps(inbox_res["open_tickets"])
assert "RAW_SECRET_PASS_8848" in local_blobs, "Role B local lookup failed to recover local_only raw_diag!"
assert "injected_path" not in local_blobs, "Untrusted external model field leaked into inbox!"
PY
pass "P0-3, P0-4, P1-3 外发零原文零路径泄露，2 条异常进收件箱，重铸笔记仅作本地记账，未知 ID 丢弃且漏报兜底立单"
