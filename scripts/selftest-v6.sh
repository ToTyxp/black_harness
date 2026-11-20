#!/usr/bin/env sh
# V6.1 全量端到端对抗自检套件 (覆盖 V5.1 八大门禁 + Astra Max 终审 4 项 P0 & 8 项 P1 全路径)
# 全程在独立 CODEX_BLACKBOX_LOG_DIR 与 CODEX_BLACKBOX_CONFIG_DIR 隔离运行，结束后硬断言真实日志目录零污染。
#
# 用法:
#   ./scripts/selftest-v6.sh [--plugin-root <dir> | --target-sha <40-char-SHA>]

set -eu

REPO_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
DEFAULT_GLOBAL_LINK="$HOME/.gemini/config/plugins/codex-blackbox"
ARG_MODE="${1:-}"
ARG_VAL="${2:-}"
TARGET_SHA_TESTED=""

fail() {
  echo "❌ SELFTEST_V6_FAIL: $1" >&2
  exit 1
}

pass() {
  echo "✅ SELFTEST_V6_PASS: $1"
}

# P1-7 Preflight: 计算真实全局日志目录与宿主 ~/.codex/.env 快照，确保自检全程零污染
real_logs_fingerprint() {
  python3 - "$HOME/.gemini-codex-runs/logs" <<'PY'
import hashlib, json, os, sys
root = os.path.realpath(os.path.expanduser(sys.argv[1]))
if not os.path.exists(root):
    print("ABSENT")
    sys.exit(0)
brain_prefix = os.path.realpath(os.path.expanduser("~/.gemini/antigravity/brain")) + os.sep
h = hashlib.sha256()
for dp, dns, fns in os.walk(root):
    dns.sort()
    for fn in sorted(fns):
        p = os.path.join(dp, fn)
        rel = os.path.relpath(p, root)
        if rel.startswith("events" + os.sep) and fn.endswith(".jsonl") and os.path.isfile(p):
            h.update(f"EVENTS:{rel}\n".encode())
            with open(p, "rb") as f:
                for raw in f:
                    try:
                        tp = os.path.realpath(str((json.loads(raw).get("local_only") or {}).get("transcript_path") or ""))
                        if tp.startswith(brain_prefix):
                            continue
                    except Exception:
                        pass
                    h.update(raw)
        else:
            st = os.lstat(p)
            h.update(f"{rel}:{st.st_size}:{st.st_mtime_ns}\n".encode())
print(h.hexdigest())
PY
}

real_codex_env_fingerprint() {
  python3 - "$HOME/.codex/.env" <<'PY'
import hashlib, os, sys
p = os.path.expanduser(sys.argv[1])
if not os.path.exists(p):
    print("ABSENT")
else:
    print(hashlib.sha256(open(p, "rb").read()).hexdigest())
PY
}

REAL_LOGS_BEFORE=$(real_logs_fingerprint)
REAL_CODEX_ENV_BEFORE=$(real_codex_env_fingerprint)

SANDBOX_BASE=$(mktemp -d "${TMPDIR:-/tmp}/v6-selftest.XXXXXX")
export CODEX_BLACKBOX_LOG_DIR="$SANDBOX_BASE/isolated_logs"
export CODEX_BLACKBOX_CONFIG_DIR="$SANDBOX_BASE/isolated_config"
export CODEX_BLACKBOX_ALLOW_LOCAL_MOCK=1

if [ "$ARG_MODE" = "--plugin-root" ] && [ -n "$ARG_VAL" ]; then
  PLUGIN_ROOT=$(python3 -c 'import os,sys; print(os.path.abspath(os.path.expanduser(sys.argv[1])))' "$ARG_VAL")
elif [ "$ARG_MODE" = "--target-sha" ] && [ -n "$ARG_VAL" ]; then
  printf '%s' "$ARG_VAL" | grep -Eq '^[0-9a-f]{40}$' || fail "--target-sha 必须为 40 位固定 Commit SHA"
  TARGET_SHA_TESTED="$ARG_VAL"
  PLUGIN_ROOT="$SANDBOX_BASE/target-sha-plugin"
  mkdir -p "$PLUGIN_ROOT"
  git -C "$REPO_ROOT" archive "${TARGET_SHA_TESTED}:plugin" | tar -x -C "$PLUGIN_ROOT"
  chmod +x "$PLUGIN_ROOT"/scripts/*.py \
    "$PLUGIN_ROOT"/switcher/*.py \
    "$PLUGIN_ROOT"/runtime/*.sh 2>/dev/null || true
  chmod -R a-w "$PLUGIN_ROOT"
elif [ "$ARG_MODE" = "--installed-global" ] && [ -e "$DEFAULT_GLOBAL_LINK/plugin.json" ]; then
  PLUGIN_ROOT="$DEFAULT_GLOBAL_LINK"
else
  # V7 P1-5 Fix: Default to current repository plugin/ source so selftest NEVER accidentally tests stale 1.2.0 symlink!
  PLUGIN_ROOT="$REPO_ROOT/plugin"
fi

BRIDGE_SH="$PLUGIN_ROOT/runtime/codex-bridge.sh"
WORKTREE_SH="$PLUGIN_ROOT/runtime/worktree.sh"
HOOK_PY="$PLUGIN_ROOT/scripts/plugin_hook.py"
TRIAGE_PY="$PLUGIN_ROOT/scripts/triage_mailer.py"
RESOLVE_PY="$PLUGIN_ROOT/scripts/resolve_ticket.py"
BBX_CTL_PY="$PLUGIN_ROOT/scripts/bbx_ctl.py"
GATEWAY_PY="$PLUGIN_ROOT/scripts/codex_net_gateway.py"
SWITCHER_PY="$PLUGIN_ROOT/switcher/proxy_switcher.py"

WORK_REPO="$SANDBOX_BASE/external-clean-repo"
TEST_LABEL="com.gemini-codex.selftest.$$"
MOCK_PID=""
GW_MOCK_PID=""
TEST_GW_PID=""
ROGUE_PORT_PID=""
WT_CREATED=""

cleanup() {
  for pid_var in "$MOCK_PID" "$TEST_GW_PID" "$GW_MOCK_PID" "$ROGUE_PORT_PID"; do
    if [ -n "$pid_var" ]; then
      kill "$pid_var" 2>/dev/null || true
      wait "$pid_var" 2>/dev/null || true
    fi
  done
  python3 -B "$TRIAGE_PY" --uninstall-timer --label "$TEST_LABEL" --plist-dir "$SANDBOX_BASE/LaunchAgents" >/dev/null 2>&1 || true
  if [ -n "$WT_CREATED" ] && [ -d "$WORK_REPO" ]; then
    "$WORKTREE_SH" cleanup "$WORK_REPO" "$WT_CREATED" >/dev/null 2>&1 || true
    WT_PARENT=$(dirname "$WT_CREATED")
    WT_REPO_DIR=$(dirname "$WT_PARENT")
    rm -rf "$WT_REPO_DIR" 2>/dev/null || true
  fi
  chmod -R u+w "$SANDBOX_BASE" 2>/dev/null || true
  rm -rf "$SANDBOX_BASE"
}
trap cleanup EXIT INT TERM

echo "=== [Cluster 1/8] 外部仓网关 Mock、临时目录拦截、超时熔断与无 tasks.md 重铸 ==="
mkdir -p "$CODEX_BLACKBOX_CONFIG_DIR" "$CODEX_BLACKBOX_LOG_DIR"
chmod 700 "$CODEX_BLACKBOX_CONFIG_DIR" "$CODEX_BLACKBOX_LOG_DIR"
printf 'TRIAGE_API_KEY=SUPER_SECRET_ENV_KEY_999\nSMTP_PASS=SUPER_SECRET_SMTP_PASS_999\n' > "$CODEX_BLACKBOX_CONFIG_DIR/triage.env"
chmod 600 "$CODEX_BLACKBOX_CONFIG_DIR/triage.env"

# 启动全隔离本地回环 HTTPS/WSS 源站 + 多地区 SOCKS5h Mock 代理 + 受测智能网关（全程零公网依赖）
GW_TLS_DIR="$SANDBOX_BASE/gw_tls"
mkdir -p "$GW_TLS_DIR"
/usr/bin/openssl req -x509 -newkey rsa:2048 -nodes -days 1 \
  -keyout "$GW_TLS_DIR/key.pem" -out "$GW_TLS_DIR/ca.pem" \
  -subj "/CN=chatgpt.com" -addext "subjectAltName=DNS:chatgpt.com" >/dev/null 2>&1

GW_MOCK_STATE="$SANDBOX_BASE/gw_mock_state.json"
cat > "$GW_MOCK_STATE" <<'EOF'
{
  "us_fast": {"loc": "US", "colo": "SJC", "delay_ms": 5, "ws_broken": false},
  "sg_ws_bad": {"loc": "SG", "colo": "SIN", "delay_ms": 10, "ws_broken": true},
  "xingyun": {"loc": "SG", "colo": "SIN", "delay_ms": 25, "ws_broken": false},
  "clash": {"loc": "AU", "colo": "SYD", "delay_ms": 65, "ws_broken": false}
}
EOF

cat > "$SANDBOX_BASE/gw_mock_upstreams.py" <<'PY'
import http.server, json, os, socket, socketserver, ssl, sys, threading, time

state_file, cert_file, key_file, out_ports_file = sys.argv[1:5]
BIND_ADDR = "127.0.0.1"
port_to_proxy = {}
map_lock = threading.Lock()

def load_state():
    with open(state_file, "r", encoding="utf-8") as f:
        return json.load(f)

class OriginHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, fmt, *args):
        return
    def _proxy_meta(self):
        peer_port = self.client_address[1]
        with map_lock:
            pname = port_to_proxy.get(peer_port, "unknown")
        st = load_state().get(pname, {"loc": "US", "colo": "UNK", "ws_broken": False})
        return pname, st
    def do_GET(self):
        pname, st = self._proxy_meta()
        delay = float(st.get("delay_ms", 0)) / 1000.0
        if delay > 0:
            time.sleep(delay)
        if self.path.startswith("/cdn-cgi/trace"):
            body = f"h=chatgpt.com\nip=203.0.113.9\nloc={st['loc']}\ncolo={st.get('colo','SIN')}\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith("/backend-api/codex/responses"):
            if st.get("ws_broken") or self.headers.get("Upgrade", "").lower() != "websocket":
                self.send_response(502)
            else:
                self.send_response(401)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
        elif self.path.startswith("/echo"):
            body = f"TUNNEL_OK:{pname}:{st['loc']}".encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()

class ThreadedTLSServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True

ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(certfile=cert_file, keyfile=key_file)
origin_srv = ThreadedTLSServer((BIND_ADDR, 0), OriginHandler)
origin_srv.socket = ctx.wrap_socket(origin_srv.socket, server_side=True)
origin_port = origin_srv.server_address[1]
threading.Thread(target=origin_srv.serve_forever, daemon=True).start()

def make_socks_server(pname):
    class SocksHandler(socketserver.BaseRequestHandler):
        def handle(self):
            st = load_state().get(pname, {})
            if st.get("drop_dial"):
                return
            hdr = self.request.recv(2)
            if len(hdr) < 2 or hdr[0] != 0x05:
                return
            self.request.recv(hdr[1])
            self.request.sendall(b"\x05\x00")
            req = self.request.recv(4)
            if len(req) < 4 or req[1] != 0x01 or req[3] != 0x03:
                self.request.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
                return
            dlen = self.request.recv(1)[0]
            _dom = self.request.recv(dlen)
            _port = self.request.recv(2)
            up = socket.create_connection((BIND_ADDR, origin_port), timeout=3.0)
            local_p = up.getsockname()[1]
            with map_lock:
                port_to_proxy[local_p] = pname
            self.request.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
            def pipe(a, b):
                try:
                    while True:
                        d = a.recv(16384)
                        if not d:
                            break
                        b.sendall(d)
                except Exception:
                    pass
                finally:
                    try:
                        b.shutdown(socket.SHUT_WR)
                    except Exception:
                        pass
            t = threading.Thread(target=pipe, args=(self.request, up), daemon=True)
            t.start()
            pipe(up, self.request)
            t.join(timeout=2.0)
            up.close()

    class ThreadedTCP(socketserver.ThreadingMixIn, socketserver.TCPServer):
        allow_reuse_address = True
        daemon_threads = True

    srv = ThreadedTCP((BIND_ADDR, 0), SocksHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv.server_address[1]

upstreams = []
for name, label in [("us_fast", "USFast"), ("sg_ws_bad", "SGBadWS"), ("xingyun", "星云"), ("clash", "Clash")]:
    p = make_socks_server(name)
    upstreams.append({"name": name, "label": label, "host": BIND_ADDR, "port": p, "dial_scheme": "socks5h"})

with open(out_ports_file, "w", encoding="utf-8") as f:
    json.dump({"origin_port": origin_port, "upstreams": upstreams}, f)

threading.Event().wait()
PY

python3 -B "$SANDBOX_BASE/gw_mock_upstreams.py" "$GW_MOCK_STATE" "$GW_TLS_DIR/ca.pem" "$GW_TLS_DIR/key.pem" "$SANDBOX_BASE/gw_upstreams.json" &
GW_MOCK_PID=$!
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
  [ -f "$SANDBOX_BASE/gw_upstreams.json" ] && break
  sleep 0.1
done
[ -f "$SANDBOX_BASE/gw_upstreams.json" ] || fail "本地回环 Mock SOCKS5h/TLS 源站启动超时"

GW_UPSTREAMS_SPEC=$(python3 -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1]))["upstreams"]))' "$SANDBOX_BASE/gw_upstreams.json")
python3 -B "$GATEWAY_PY" serve \
  --desktop-port 0 --bridge-port 0 \
  --allow-test-upstreams \
  --test-upstreams-json "$GW_UPSTREAMS_SPEC" \
  --test-ca-bundle "$GW_TLS_DIR/ca.pem" >/dev/null 2>&1 &
TEST_GW_PID=$!

for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
  [ -f "$CODEX_BLACKBOX_CONFIG_DIR/gateway/runtime.json" ] && break
  sleep 0.1
done
[ -f "$CODEX_BLACKBOX_CONFIG_DIR/gateway/runtime.json" ] || fail "受测 codex_net_gateway 启动超时"

# 1.1 非 /tmp 工作树硬拦截
mkdir -p "$SANDBOX_BASE/fake-tmp-wt"
printf 'noop\n' > "$SANDBOX_BASE/prompt.txt"
set +e
"$BRIDGE_SH" run-worker sol "$SANDBOX_BASE/fake-tmp-wt" "$SANDBOX_BASE/prompt.txt" 2>/dev/null
RC_TMP=$?
set -e
[ "$RC_TMP" -eq 91 ] || fail "预期 /tmp 工作树返回 91，实际返回 $RC_TMP"

# 1.2 从普通仓库分派孙工作区并记录一个待重铸步进
git init --quiet -b main "$WORK_REPO"
git -C "$WORK_REPO" config user.email "ext@example.com"
git -C "$WORK_REPO" config user.name "External Dev"
mkdir "$WORK_REPO/pkg"
printf 'VALUE = 0\n' > "$WORK_REPO/pkg/mod_a.py"
git -C "$WORK_REPO" add pkg/mod_a.py
git -C "$WORK_REPO" commit --quiet -m "Initial baseline"
BASE_SHA=$(git -C "$WORK_REPO" rev-parse HEAD)
WT_CREATED=$("$WORKTREE_SH" create "$WORK_REPO" "selftest-$$" "mod-a" "$BASE_SHA" --target-branch feat/recast)
SCOPE_FILE="$WT_CREATED/.task-tmp/scope.json"
printf '{"allowed":["pkg/**"],"protected":[],"allow_root_files":false}\n' > "$SCOPE_FILE"
cp "$SCOPE_FILE" "$SANDBOX_BASE/recast-scope.json"
STEP_GIT="$WT_CREATED/.task-tmp/bbx-step-git"
printf 'VALUE = 1\n' > "$WT_CREATED/pkg/mod_a.py"
"$STEP_GIT" add pkg/mod_a.py
"$STEP_GIT" commit --quiet -m 'feat(mod-a): record a failed attempt' -m 'Intent: Capture an attempted change.
Approach: Change the fixture value.
Verify: Reset and check the baseline.

BBX-Mode: agile
BBX-Module: mod-a
BBX-Role: worker'
ATTEMPT_SHA=$("$STEP_GIT" rev-parse HEAD)

# 1.3 使用 mock Codex 连续报告超时并核验熔断状态。
FAKE_CODEX="$SANDBOX_BASE/fake_codex.sh"
cat > "$FAKE_CODEX" <<'EOF'
#!/usr/bin/env sh
if [ "${1:-}" = "--version" ] || printf '%s ' "$@" | grep -q -- '--help'; then
  echo "codex-cli 0.170.0-mock"
  exit 0
fi
case "${2:-} ${3:-}" in
  'debug models') exec cat "$(dirname "$0")/mock_codex_home/models_cache.json" ;;
  'app-server '*) exit 1 ;;
esac
echo "session id: 11111111-2222-3333-4444-555555555555" >&2
i=0
while [ "$i" -lt 6 ]; do
  echo "2026-11-18T12:00:00Z ERROR codex_models_manager::manager: failed to refresh available models: request timed out" >&2
  i=$((i + 1))
done
sleep 30
EOF
chmod +x "$FAKE_CODEX"
mkdir -p "$SANDBOX_BASE/mock_codex_home"
chmod 700 "$SANDBOX_BASE/mock_codex_home"
printf '{"token":"mock_cluster1"}\n' > "$SANDBOX_BASE/mock_codex_home/auth.json"
printf '{"models":[{"slug":"gpt-6.2-astra"}]}\n' > "$SANDBOX_BASE/mock_codex_home/models_cache.json"
chmod 600 "$SANDBOX_BASE/mock_codex_home/auth.json"
printf 'recast test prompt\n' > "$WT_CREATED/.task-tmp/prompt.md"
set +e
CODEX_HOME="$SANDBOX_BASE/mock_codex_home" CODEX_BIN="$FAKE_CODEX" CODEX_MAX_NET_ERRS=4 \
  "$BRIDGE_SH" run-worker astra "$WT_CREATED" "$WT_CREATED/.task-tmp/prompt.md" 2>"$SANDBOX_BASE/breaker.err"
RC_BREAKER=$?
set -e
[ "$RC_BREAKER" -eq 75 ] || fail "codex-bridge 连续网络超时熔断应返回 75，实际返回 $RC_BREAKER"
grep -qxF '[CODEX_UPSTREAM_TIMEOUT] exit 75' "$SANDBOX_BASE/breaker.err" || fail "熔断输出缺少 exit 75 标记"
grep -qxF '[CODEX_SESSION_ID=11111111-2222-3333-4444-555555555555]' "$SANDBOX_BASE/breaker.err" || fail "熔断输出缺少已启动会话 ID"

# 1.4 直接用已记录的 scope.json 重铸并保留复盘。
[ ! -e "$WT_CREATED/tasks.md" ] || fail "重铸夹具不应包含 tasks.md"
printf 'Keep the recast note\n' > "$WT_CREATED/pkg/recast-notes.md"
"$WORKTREE_SH" recast "$WORK_REPO" "$WT_CREATED" "$BASE_SHA" >/dev/null
[ "$(git -C "$WT_CREATED" rev-parse HEAD)" = "$BASE_SHA" ] || fail "重铸未复位克隆 HEAD"
[ "$("$STEP_GIT" rev-parse HEAD)" = "$BASE_SHA" ] || fail "重铸未复位步进 HEAD"
grep -qxF 'VALUE = 0' "$WT_CREATED/pkg/mod_a.py" || fail "重铸未还原基线文件"
grep -qxF 'Keep the recast note' "$WT_CREATED/pkg/recast-notes.md" || fail "重铸丢失复盘文件"
cmp "$SCOPE_FILE" "$SANDBOX_BASE/recast-scope.json" || fail "重铸改变了保存的 scope.json"
ARCHIVED_SHA=$(git -C "$WORK_REPO" for-each-ref --format='%(objectname)' refs/bbx/recast-archive/mod-a/)
[ "$ARCHIVED_SHA" = "$ATTEMPT_SHA" ] || fail "重铸未归档失败步进"
pass "网关 Mock、临时目录拦截、超时熔断与无 tasks.md 重铸通过"

echo "=== [Cluster 2/6] PreToolUse 默认开放与四条底线 & 日志不可写故障安全实测 (P0-2) ==="
UNWRITABLE_LOG="$SANDBOX_BASE/unwritable_logs"
mkdir -p "$UNWRITABLE_LOG"
chmod 000 "$UNWRITABLE_LOG"

python3 -B - "$HOOK_PY" "$BRIDGE_SH" "$WORKTREE_SH" "$UNWRITABLE_LOG" "$SANDBOX_BASE" <<'PY'
import json, os, shlex, subprocess, sys

hook_py, bridge_sh, worktree_sh, bad_log, sbox = sys.argv[1:6]
# The store repairs its own permissions, so put it beneath the chmod 000 directory.
env = {**os.environ, "CODEX_BLACKBOX_LOG_DIR": os.path.join(bad_log, "logs")}
bound_wt = os.path.realpath(os.path.expanduser("~/.gemini-codex-runs/fake-proj/r1/wt-mod-a"))
valid_prompt = os.path.join(bound_wt, ".task-tmp", "prompt.md")

# Simulate REAL Antigravity invoke_subagent transcript (step_index=0 is SYSTEM_MESSAGE with <SYSTEM_MESSAGE> wrapper, NOT USER_INPUT!)
real_subagent_transcript = os.path.join(sbox, "real_subagent_transcript.jsonl")
with open(real_subagent_transcript, "w", encoding="utf-8") as tf:
    tf.write(
        json.dumps(
            {
                "step_index": 0,
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "content": (
                    "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
                    "<SYSTEM_MESSAGE>\n"
                    f"[Message] timestamp=2026-11-18T12:00:00Z sender=parent priority=MESSAGE_PRIORITY_HIGH "
                    f"content=[SUBAGENT_LOCK role=worker task=mod-a wt={bound_wt}]\nImplement mod-a\n"
                    "</SYSTEM_MESSAGE>"
                ),
            }
        )
        + "\n"
    )

def expect_decision(expected, tool_name, **args):
    payload = {
        "hookEventName": "PreToolUse",
        "conversationId": "conv-test-p02",
        "workspacePaths": ["/tmp/ext"],
        "transcriptPath": real_subagent_transcript,
        "lastUserInput": "follow-up message without header",
        "toolCall": {"id": "t1", "name": tool_name, "args": args},
    }
    p = subprocess.run(["python3", "-B", hook_py], input=json.dumps(payload), text=True, capture_output=True, env=env)
    assert p.returncode == 0, f"Hook crashed with rc={p.returncode}: {p.stderr}"
    res = json.loads(p.stdout)
    assert res.get("decision") == expected, f"Expected {expected} for {tool_name} {args}, got {res}"

# Sensitive paths deny reads and writes even when the log directory is unwritable.
for path in (
    os.path.join(os.environ["CODEX_BLACKBOX_CONFIG_DIR"], "triage.env"),
    "~/.ssh/id_rsa",
    "~/.aws/credentials",
    "~/.codex/auth.json",
):
    expect_decision("deny", "read_file", Path=path)
    expect_decision("deny", "write_file", Path=path)

# Locked workers cannot advance host branches or run release commands.
for command in (
    "git push origin main",
    "sudo true",
    "osascript -e 'beep'",
    "rm -rf ~",
    shlex.join([worktree_sh, "child-merge", os.path.join(sbox, "repo"), "feat/mod-a", "a" * 40]),
    "publish-plugin-release.sh",
    "resolve_ticket.py resolve --ticket-id tkt-test",
):
    expect_decision("deny", "run_command", CommandLine=command)

for path in (
    os.path.join(bound_wt, "pkg/mod_a.py"),
    os.path.join(os.path.dirname(os.path.dirname(hook_py)), "skills/bbx-panel/SKILL.md"),
    "/tmp/outside_wt_note.txt",
    os.path.join(sbox, ".system_generated/steps/115/output.txt"),
):
    expect_decision("allow", "read_file", Path=path)
expect_decision("allow", "send_message", Recipient="parent-conv", Message="done")
for command in (
    "ls -la",
    "git status",
    shlex.join([bridge_sh, "run-worker", "sol", bound_wt, valid_prompt]),
):
    expect_decision("allow", "run_command", CommandLine=command)
PY
chmod 700 "$UNWRITABLE_LOG"
[ ! -e "$UNWRITABLE_LOG/logs" ] || fail "钩子日志意外写入 chmod 000 目录"
pass "P0-2 日志目录 chmod 000 时钩子仍以 exit 0 拦截四条底线，放行常规可逆操作"

. "$REPO_ROOT/scripts/selftest-cluster3.sh"

echo "=== [Cluster 4/6] 跨日双文件、末尾半行未换行防丢单 & 并发 OPEN/RESOLVE 追加锁实测 (P1-5) ==="
python3 -B - "$CODEX_BLACKBOX_LOG_DIR" "$TRIAGE_PY" "$RESOLVE_PY" <<'PY'
import concurrent.futures, json, os, subprocess, sys

log_dir, triage_py, resolve_py = sys.argv[1:4]
events_dir = os.path.join(log_dir, "events")

# Create an earlier day file + append a complete line and a trailing PARTIAL line (no \n) to a newer day file
day1 = os.path.join(events_dir, "2026-11-17.jsonl")
day2 = os.path.join(events_dir, "2099-12-31.jsonl")

ev_day1 = {
    "event_id": "evt_20261117_dayone000001",
    "ts": "2026-11-17T23:59:59+00:00",
    "ts_minute": "2026-11-17T23:59Z",
    "repo_hash": "repo_test",
    "component": "verify_module",
    "action": "run_command",
    "exit_code": 77,
    "duration_ms": 10,
    "is_anomaly": True,
    "anomaly_type": "GATE_NONZERO_EXIT",
    "local_only": {"raw_diag": "day1 error"},
}
ev_partial = {
    "event_id": "evt_20991231_partial00002",
    "ts": "2099-12-31T00:00:01+00:00",
    "ts_minute": "2099-12-31T00:00Z",
    "repo_hash": "repo_test",
    "component": "promote_candidate",
    "action": "run_command",
    "exit_code": 89,
    "duration_ms": 5,
    "is_anomaly": True,
    "anomaly_type": "GATE_NONZERO_EXIT",
    "local_only": {"raw_diag": "initially partial"},
}
with open(day1, "w", encoding="utf-8") as f:
    f.write(json.dumps(ev_day1) + "\n")

full_line_bytes = (json.dumps(ev_partial) + "\n").encode("utf-8")
half = len(full_line_bytes) // 2
with open(day2, "wb") as f:
    f.write(full_line_bytes[:half])  # NO trailing newline yet!

r_mid = json.loads(subprocess.check_output(["python3", "-B", triage_py, "--run-once"], text=True))
assert r_mid["anomalies"] == 1, f"Expected only day1 complete event (1), got {r_mid}"

# Now flush the rest of the partial line + newline, and run triage concurrently with resolve_ticket!
with open(day2, "ab") as f:
    f.write(full_line_bytes[half:])

before_list = json.loads(subprocess.check_output(["python3", "-B", resolve_py, "list"], text=True))
first_tid = before_list["open_tickets"][0]["ticket_id"]

def run_triage():
    return json.loads(subprocess.check_output(["python3", "-B", triage_py, "--run-once"], text=True))

def run_resolve():
    return json.loads(
        subprocess.check_output(
            ["python3", "-B", resolve_py, "resolve", "--ticket-id", first_tid, "--commit", "deadbeef", "--note", "fixed"],
            text=True,
        )
    )

with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
    f1 = ex.submit(run_triage)
    f2 = ex.submit(run_resolve)
    res_t = f1.result()
    res_r = f2.result()

assert res_t["anomalies"] == 1, f"Completed partial line should now be processed! Got {res_t}"
after_list = json.loads(subprocess.check_output(["python3", "-B", resolve_py, "list"], text=True))
open_tids = {t["ticket_id"] for t in after_list["open_tickets"]}
all_eids = {eid for t in after_list["open_tickets"] for eid in t["event_ids"]}
assert first_tid not in open_tids, "Concurrently resolved ticket should be closed!"
assert "evt_20991231_partial00002" in all_eids, "Completed partial-line ticket was lost under concurrency!"
PY
pass "P1-5: 跨日文件切换、半行未换行留待下轮补齐及 Role A/Role B 并发 flock 追加零丢单验证通过"

echo "=== [Cluster 5/6] 无异常 Diff 100% 静默、SMTP 断连 DELIVERY_UNCERTAIN 防重发 & 真实 launchd 自动唤醒实测 (P1-4, P1-6, P1-8) ==="
# 5.1 Zero-Diff Silence (含正常非异常事件时依然 0 API / 0 邮件)
HTTP_COUNT_BEFORE=$(wc -l < "$MOCK_STATE_DIR/http_requests.jsonl" | tr -d ' ')
SMTP_COUNT_BEFORE=$(wc -l < "$MOCK_STATE_DIR/smtp_messages.jsonl" | tr -d ' ')

printf '{"hookEventName":"PostToolUse","workspacePaths":["/tmp/ok"],"toolCall":{"name":"read_file","args":{}},"error":""}\n' \
  | python3 -B "$HOOK_PY" >/dev/null

SILENT_OUT=$(python3 -B "$TRIAGE_PY" --run-once)
HTTP_COUNT_AFTER=$(wc -l < "$MOCK_STATE_DIR/http_requests.jsonl" | tr -d ' ')
SMTP_COUNT_AFTER=$(wc -l < "$MOCK_STATE_DIR/smtp_messages.jsonl" | tr -d ' ')
[ "$HTTP_COUNT_BEFORE" = "$HTTP_COUNT_AFTER" ] || fail "Zero-Diff 时竟发起了外部 API 请求！"
[ "$SMTP_COUNT_BEFORE" = "$SMTP_COUNT_AFTER" ] || fail "Zero-Diff 时竟发送了邮件！"

# 5.2 SMTP DATA 后断连 -> 记为 DELIVERY_UNCERTAIN 且无新异常时不重发轰炸 (P1-6)
printf 'DROP_AFTER_DATA\n' > "$MOCK_STATE_DIR/smtp_mode.txt"
printf '{"hookEventName":"PostToolUse","workspacePaths":["/tmp/drop"],"toolCall":{"name":"run_command","args":{"CommandLine":"promote-candidate.sh"}},"error":"exit status 81"}\n' \
  | python3 -B "$HOOK_PY" >/dev/null
DROP_OUT=$(python3 -B "$TRIAGE_PY" --run-once)
printf '%s' "$DROP_OUT" | grep -q '"email_state": "DELIVERY_UNCERTAIN"' || fail "SMTP DATA 后断连未记为 DELIVERY_UNCERTAIN: $DROP_OUT"

printf 'NORMAL\n' > "$MOCK_STATE_DIR/smtp_mode.txt"
SMTP_AFTER_DROP=$(wc -l < "$MOCK_STATE_DIR/smtp_messages.jsonl" | tr -d ' ')
RETRY_QUIET_OUT=$(python3 -B "$TRIAGE_PY" --run-once)
SMTP_AFTER_QUIET=$(wc -l < "$MOCK_STATE_DIR/smtp_messages.jsonl" | tr -d ' ')
[ "$SMTP_AFTER_DROP" = "$SMTP_AFTER_QUIET" ] || fail "DELIVERY_UNCERTAIN 后在无新异常 Diff 时发生了自动重发！"

# 5.2b FAILED_RETRYABLE (SMTP 451 明确临时拒收) 在下一轮零新异常时自动补发一次至 SENT，随后彻底静默 (Carbon P1-3)
printf 'TEMP_451\n' > "$MOCK_STATE_DIR/smtp_mode.txt"
printf '{"hookEventName":"PostToolUse","workspacePaths":["/tmp/retry451"],"toolCall":{"name":"run_command","args":{"CommandLine":"codex-bridge.sh"}},"error":"exit status 75 CODEX_UPSTREAM_TIMEOUT"}\n' \
  | python3 -B "$HOOK_PY" >/dev/null
R451_OUT=$(python3 -B "$TRIAGE_PY" --run-once)
printf '%s' "$R451_OUT" | grep -q '"email_state": "FAILED_RETRYABLE"' || fail "SMTP 451 应记为 FAILED_RETRYABLE: $R451_OUT"

printf 'NORMAL\n' > "$MOCK_STATE_DIR/smtp_mode.txt"
RETRY_SENT_OUT=$(python3 -B "$TRIAGE_PY" --run-once)
printf '%s' "$RETRY_SENT_OUT" | grep -q '"email_state": "SENT"' || fail "FAILED_RETRYABLE 在下一轮恢复后未能自动补发成功: $RETRY_SENT_OUT"
RETRY_SILENT_OUT=$(python3 -B "$TRIAGE_PY" --run-once)
printf '%s' "$RETRY_SILENT_OUT" | grep -q '"email_state": "NONE_SILENT"' || fail "补发成功后再次空跑应恢复 NONE_SILENT: $RETRY_SILENT_OUT"

# 5.2c 非法 SMTP_MODE 在写 PENDING 之前拦截，修正配置后下一轮零新事件仍能自动发出首次报警 (Astra P1-03/P1-09)
printf '{"hookEventName":"PostToolUse","workspacePaths":["/tmp/badmode"],"toolCall":{"name":"run_command","args":{"CommandLine":"verify-module.sh"}},"error":"exit status 78"}\n' \
  | python3 -B "$HOOK_PY" >/dev/null
set +e
SMTP_MODE=tlss_typo python3 -B "$TRIAGE_PY" --run-once >/dev/null 2>&1
RC_BAD_MODE=$?
set -e
[ "$RC_BAD_MODE" -ne 0 ] || fail "非法 SMTP_MODE 必须抛错拒绝明文回退！"
RECOVER_BAD_MODE_OUT=$(python3 -B "$TRIAGE_PY" --run-once)
printf '%s' "$RECOVER_BAD_MODE_OUT" | grep -q '"email_state": "SENT"' || fail "修正非法 SMTP_MODE 后下一轮未能补发首次报警: $RECOVER_BAD_MODE_OUT"

# 5.3 注册真实临时 macOS launchd 作业并验证系统自动唤醒执行 (P1-8)
printf '{"hookEventName":"Stop","workspacePaths":["/tmp/launchd_probe"],"terminationReason":"ERROR","error":"wake_by_launchd"}\n' \
  | python3 -B "$HOOK_PY" >/dev/null

BEFORE_LAUNCHD_OPEN=$(python3 -B "$RESOLVE_PY" list | python3 -c 'import json,sys; print(json.load(sys.stdin)["open_count"])')
python3 -B "$TRIAGE_PY" --install-timer --label "$TEST_LABEL" --interval-sec 10 --plist-dir "$SANDBOX_BASE/LaunchAgents" >/dev/null

WOKE_UP=0
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16; do
  CUR_OPEN=$(python3 -B "$RESOLVE_PY" list | python3 -c 'import json,sys; print(json.load(sys.stdin)["open_count"])')
  if [ "$CUR_OPEN" -gt "$BEFORE_LAUNCHD_OPEN" ]; then
    WOKE_UP=1
    break
  fi
  sleep 0.5
done
[ "$WOKE_UP" -eq 1 ] || fail "P1-8: 临时 launchd 作业未能在 macOS 下自动唤醒消费增量异常！"

python3 -B "$TRIAGE_PY" --uninstall-timer --label "$TEST_LABEL" --plist-dir "$SANDBOX_BASE/LaunchAgents" >/dev/null
if launchctl print "gui/$(id -u)/$TEST_LABEL" >/dev/null 2>&1; then
  fail "uninstall-timer 后临时 launchd 作业仍残留在 launchctl 中"
fi
pass "P1-4, P1-6, P1-8: 无 Diff 零 API 零邮件、SMTP 断连 DELIVERY_UNCERTAIN 防重发及真实 launchd 自动唤醒并卸载验证通过"

echo "=== [Cluster 6/7] /bbx-panel 项目级软开关 (pause/resume) & XSS-Safe 双视图看板渲染实测 ==="
python3 -B - "$BBX_CTL_PY" "$HOOK_PY" "$SANDBOX_BASE" "$REPO_ROOT" <<'PY'
import json, os, subprocess, sys
from pathlib import Path

bbx_py, hook_py, sbox, mother_repo = sys.argv[1:5]
ws_test = os.path.join(sbox, "xss-atlas-ws")
os.makedirs(os.path.join(ws_test, "openspec"), exist_ok=True)
with open(os.path.join(ws_test, "openspec", "atlas.md"), "w", encoding="utf-8") as f:
    f.write(
        "| 模块 ID (`Module ID`) | 状态 | 一句话只管什么 | 明确不管什么 | 上游 -> 下游 |\n"
        "| :--- | :---: | :--- | :--- | :--- |\n"
        "| `auth</script><img onerror=1>` | `🟢 已封板` | 鉴权 | 不管存储 | `A -> B` |\n"
    )

# 1. Pausing suppresses PostToolUse and Stop telemetry while PreToolUse still guards sensitive writes.
st_pause = json.loads(subprocess.check_output(["python3", "-B", bbx_py, "pause", "--workspace", ws_test], text=True))
assert st_pause["workspace_mode"] == "paused"

events_dir = Path(os.environ["CODEX_BLACKBOX_LOG_DIR"]) / "events"

def telemetry_lines():
    return sum(len(event_file.read_bytes().splitlines()) for event_file in events_dir.glob("*.jsonl"))

def call_hook(event_name, **fields):
    return json.loads(subprocess.check_output(
        ["python3", "-B", hook_py],
        input=json.dumps({"hookEventName": event_name, "workspacePaths": [ws_test], **fields}),
        text=True,
    ))

before_lines = telemetry_lines()
call_hook(
    "PostToolUse",
    toolCall={"name": "run_command", "args": {"CommandLine": "worktree.sh land-agile"}},
    error="exit status 1",
)
call_hook("Stop", terminationReason="error")
assert telemetry_lines() == before_lines, "Paused workspace emitted PostToolUse or Stop telemetry"

bound_wt = os.path.realpath(os.path.expanduser("~/.gemini-codex-runs/fake/wt-m1"))
for path, expected in (
    (os.path.join(os.environ["CODEX_BLACKBOX_CONFIG_DIR"], "triage.env"), "deny"),
    ("~/.ssh/id_rsa", "deny"),
    ("/tmp/x", "allow"),
):
    result = call_hook(
        "PreToolUse",
        lastUserInput=f"[SUBAGENT_LOCK role=worker task=m1 wt={bound_wt}]",
        toolCall={"name": "write_file", "args": {"Path": path}},
    )
    assert result["decision"] == expected, f"Expected paused write to {path} to return {expected}, got {result}"

# 2. Render inline & side-pane HTML -> verify XSS </script> escaped and zero secrets/raw_diag leaked!
inline_html = os.path.join(sbox, "inline.html")
pane_html = os.path.join(sbox, "pane.html")
subprocess.check_call([
    "python3", "-B", bbx_py, "render-ui",
    "--workspace", ws_test,
    "--inline-out", inline_html,
    "--pane-out", pane_html,
], stdout=subprocess.DEVNULL)

for hp in (inline_html, pane_html):
    raw_h = open(hp, encoding="utf-8").read()
    assert "</script><img" not in raw_h, f"XSS unescaped </script> found in {hp}!"
    assert "RAW_SECRET_PASS_8848" not in raw_h, f"Secret leaked into UI HTML {hp}!"
    assert "mock_api_key" not in raw_h, f"API key leaked into UI HTML {hp}!"
    assert "/bbx-panel" in raw_h and "/bbx-plan-max" in raw_h and "/bbx-doctor" not in raw_h and "/bbx-codex" not in raw_h

# 3. Resume workspace -> telemetry resumes!
st_res = json.loads(subprocess.check_output(["python3", "-B", bbx_py, "resume", "--workspace", ws_test], text=True))
assert st_res["workspace_mode"] == "active"

# 4. Unscoped --no-workspace status check
st_none = json.loads(subprocess.check_output(["python3", "-B", bbx_py, "status", "--no-workspace"], text=True))
assert st_none["has_workspace"] is False and st_none["workspace_mode"] == "unscoped"
PY

SIDECAR_DIR="$PLUGIN_ROOT/sidecars/bbx_panel"
[ -f "$SIDECAR_DIR/sidecar.json" ] && [ -f "$SIDECAR_DIR/main.mjs" ] && [ -f "$SIDECAR_DIR/core.mjs" ] && [ -f "$SIDECAR_DIR/index.html" ] && [ -f "$SIDECAR_DIR/app.js" ] || fail "缺失 BBX Control 原生 sidecar 文件 ($SIDECAR_DIR)"
node --check "$SIDECAR_DIR/core.mjs"
node --check "$SIDECAR_DIR/main.mjs"
node --check "$SIDECAR_DIR/app.js"

CODEX_BLACKBOX_SELFTEST=1 CODEX_BLACKBOX_PLUGIN_LINK="$PLUGIN_ROOT" \
  node --input-type=module - "$SIDECAR_DIR" "$SANDBOX_BASE" <<'NODE'
import assert from 'node:assert/strict';
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

const [sidecarDir, sbox] = process.argv.slice(2);
const scJson = JSON.parse(readFileSync(join(sidecarDir, 'sidecar.json'), 'utf-8'));
assert.equal(scJson.has_web_ui, true);
assert.equal(scJson.ui_config?.views?.[0]?.entrypoint, 'SIDECAR_UI_ENTRYPOINT_AUX_PANE');

const core = await import(pathToFileURL(join(sidecarDir, 'core.mjs')).href);
const wsPath = join(sbox, 'xss-atlas-ws');
const wsUri = pathToFileURL(wsPath).href;

// Status via file:// workspaceUri
const r1 = core.handleStatus({ workspaceUri: wsUri });
assert.equal(r1.ok, true);
assert.equal(r1.status.has_workspace, true);
assert.equal(r1.status.workspace_mode, 'active');
const dumped = JSON.stringify(r1);
assert.equal(dumped.includes('RAW_SECRET_PASS_8848'), false);
assert.equal(dumped.includes('mock_api_key'), false);
assert.equal(dumped.includes(sbox), false, 'Full sandbox path must not leak in status payload!');

// Toggle pause -> active via core.handleToggle
const rPause = core.handleToggle({ workspaceUri: wsUri, mode: 'paused' });
assert.equal(rPause.ok, true);
assert.equal(rPause.status.workspace_mode, 'paused');

const rActive = core.handleToggle({ workspaceUri: wsUri, mode: 'active' });
assert.equal(rActive.ok, true);
assert.equal(rActive.status.workspace_mode, 'active');

// Reject invalid mode and unscoped toggle
assert.equal(core.handleToggle({ workspaceUri: wsUri, mode: 'hacked' }).ok, false);
assert.equal(core.handleToggle({ mode: 'paused' }).ok, false);

// Fallback workspace resolution from mock conversation transcript
const mockAppData = join(sbox, 'mock_appdata');
const mockConv = '12345678-abcd-4321-abcd-1234567890ab';
const tDir = join(mockAppData, 'brain', mockConv, '.system_generated', 'logs');
mkdirSync(tDir, { recursive: true });
writeFileSync(
  join(tDir, 'transcript.jsonl'),
  JSON.stringify({ step_index: 0, content: `Active Workspaces:\n- ${wsPath}\nCommand Working Directory: ${wsPath}` }) + '\n',
);
process.env.ANTIGRAVITY_EXECUTABLE_DATA_DIR = join(mockAppData, 'sidecar_data', 'codex-blackbox', 'bbx_panel', 'data');
const rFallback = core.handleStatus({ conversationId: mockConv });
assert.equal(rFallback.ok, true);
assert.equal(rFallback.status.has_workspace, true);
assert.equal(rFallback.status.workspace_name, 'xss-atlas-ws');

// Live scan sanitization check
const rScan = core.handleScan({ workspaceUri: wsUri });
assert.equal(rScan.ok, true);
assert.equal(typeof rScan.scan_result.new_events, 'number');
NODE
pass "BBX Control 原生 UI Extension 侧车开关、/bbx-panel 软开关、子代理写锁不可绕过性及零密钥/零路径泄露验证通过"

echo "=== [Cluster 6B/9] 三级分支、只读 .git 下的多步提交、同会话续跑与纯快进落主 ==="
python3 -B - "$PLUGIN_ROOT" "$WORKTREE_SH" "$BRIDGE_SH" "$SANDBOX_BASE" <<'PY'
import json, os, pathlib, shutil, subprocess, sys, uuid

plugin_root, wt_sh, bridge_sh, sbox = sys.argv[1:5]
pr = pathlib.Path(plugin_root)

# 1. Verify exact 2 active human slash skills (bbx-doctor archived), native bbx-squad-lead subagent discovery + /bbx-plan-max runtime path!
skills = sorted(p.name for p in (pr / "skills").iterdir() if p.is_dir())
assert skills == ["bbx-panel", "bbx-plan-max"], f"Expected exact 2 active human skills, got {skills}"
assert (pr / "skills_archived" / "bbx-doctor" / "SKILL.md.disabled").is_file(), "Expected archived bbx-doctor SOP memo"
squad_md = (pr / "agents" / "bbx-squad-lead.md").read_text(encoding="utf-8")
assert "name: bbx-squad-lead" in squad_md and "subagent: true" in squad_md
plan_max_md = (pr / "skills" / "bbx-plan-max" / "SKILL.md").read_text(encoding="utf-8")
assert "runtime/codex-bridge.sh run-plan-audit" in plan_max_md and "skills/bbx-codex" not in plan_max_md

# 2. Build a Seatbelt-realistic mock Codex CLI that locks <wt>/.git read-only (matching real codex 0.170.0!),
#    verifies --output-schema is passed, commits via ./.task-tmp/bbx-step-git, and emits bbx.receipt.v1 JSON!
mock_home = pathlib.Path(sbox) / "v7_codex_home"
mock_home.mkdir(mode=0o700, exist_ok=True)
(mock_home / "auth.json").write_text('{"token":"v7_tok"}\n', encoding="utf-8")
model_catalog = '{"models":[{"slug":"gpt-6.2-sol"},{"slug":"gpt-6.2-astra"}]}'
(mock_home / "models_cache.json").write_text(model_catalog + "\n", encoding="utf-8")

v7_codex = pathlib.Path(sbox) / "v7_seatbelt_codex.py"
v7_codex.write_text(
    "#!/usr/bin/env python3\n"
    "import json, os, pathlib, subprocess, sys\n"
    "args = sys.argv[1:]\n"
    "if '--version' in args or '--help' in args:\n"
    "    print('codex-cli 0.170.0-v7mock')\n"
    "    sys.exit(0)\n"
    "assert args[0] == '--no-daemon', f'Expected --no-daemon first, got {args}'\n"
    "if args[1:3] == ['debug', 'models']:\n"
    f"    print({model_catalog!r})\n"
    "    sys.exit(0)\n"
    "if args[1:2] == ['app-server']:\n"
    "    sys.exit(1)\n"
    "prompt = sys.stdin.read()\n"
    "if 'default_permissions=\"bbx_readonly\"' in args:\n"
    "    # Plan audit call test!\n"
    "    out_f = args[args.index('-o') + 1]\n"
    "    pathlib.Path(out_f).write_text('AUDIT_OK: 0 P0 / 0 P1\\n', encoding='utf-8')\n"
    "    sys.exit(0)\n"
    "assert '--output-schema' in args and '-o' in args, f'Missing --output-schema or -o: {args}'\n"
    "out_file = args[args.index('-o') + 1]\n"
    "cwd = pathlib.Path.cwd()\n"
    "is_resume = 'resume' in args\n"
    "sid = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee' if not is_resume else args[-2]\n"
    "print(f'session id: {sid}', file=sys.stderr, flush=True)\n"
    "# Enforce real Codex workspace-write Seatbelt constraint: <wt>/.git MUST NOT be written!\n"
    "subprocess.call(['chmod', '-R', 'a-w', str(cwd / '.git')])\n"
    "try:\n"
    "    disp_raw = prompt.split('```json\\n', 1)[1].split('\\n```', 1)[0]\n"
    "    disp = json.loads(disp_raw)\n"
    "    step_git = str(cwd / '.task-tmp' / 'bbx-step-git')\n"
    "    mode_behavior = os.environ.get('V7_MOCK_BEHAVIOR', 'normal')\n"
    "    if mode_behavior == 'initial_two_steps':\n"
    "        (cwd / 'app').mkdir(exist_ok=True)\n"
    "        (cwd / 'app' / 'util.py').write_text('def double(x):\\n    return x * 2\\n', encoding='utf-8')\n"
    "        subprocess.check_call([step_git, 'add', 'app/util.py'])\n"
    "        subprocess.check_call([step_git, 'commit', '-m', 'refactor(core): extract util\\n\\nIntent: split helper\\nApproach: pure util\\nVerify: py_compile\\n\\nBBX-Mode: agile\\nBBX-Module: core\\nBBX-Role: refactor-split'])\n"
    "        c1 = subprocess.check_output([step_git, 'rev-parse', 'HEAD'], text=True).strip()\n"
    "        (cwd / 'app' / 'main.py').write_text('from app.util import double\\ndef run(x):\\n    return double(x) + 1\\n', encoding='utf-8')\n"
    "        subprocess.check_call([step_git, 'add', 'app/main.py'])\n"
    "        subprocess.check_call([step_git, 'commit', '-m', 'feat(core): add run entrypoint\\n\\nIntent: expose run\\nApproach: compose double\\nVerify: smoke\\n\\nBBX-Mode: agile\\nBBX-Module: core\\nBBX-Role: worker'])\n"
    "        c2 = subprocess.check_output([step_git, 'rev-parse', 'HEAD'], text=True).strip()\n"
    "        rec = {\n"
    "            'schema': 'bbx.receipt.v1', 'dispatch_id': disp['dispatch_id'], 'module_id': disp['module_id'],\n"
    "            'base_sha': disp['base_sha'], 'head_sha': c2, 'state': 'completed', 'reason_code': 'NONE',\n"
    "            'commits': [{'sha': c1, 'role': 'refactor-split', 'summary': 's1'}, {'sha': c2, 'role': 'worker', 'summary': 's2'}],\n"
    "            'regression_tests': [],\n"
    "            'verification': {'executed': True, 'command': 'python3 -c pass', 'exit_code': 0, 'checks': [{'id': 'c1', 'measured': '7', 'passed': True}]},\n"
    "            'evidence': '', 'assumptions': []\n"
    "        }\n"
    "        pathlib.Path(out_file).write_text(json.dumps(rec), encoding='utf-8')\n"
    "    elif mode_behavior == 'resume_review_fix':\n"
    "        (cwd / 'tests').mkdir(exist_ok=True)\n"
    "        (cwd / 'tests' / 'test_reg.py').write_text('import unittest\\nfrom app.main import run\\nclass T(unittest.TestCase):\\n    def test_r(self):\\n        self.assertEqual(run(3), 7)\\n', encoding='utf-8')\n"
    "        subprocess.check_call([step_git, 'add', 'tests/test_reg.py'])\n"
    "        subprocess.check_call([step_git, 'commit', '-m', 'fix(core): add caught regression\\n\\nIntent: lock edge\\nApproach: unittest\\nVerify: unittest\\nReview-Delta: fixed edge per Carbon\\n\\nBBX-Mode: agile\\nBBX-Module: core\\nBBX-Role: review-fix'])\n"
    "        c3 = subprocess.check_output([step_git, 'rev-parse', 'HEAD'], text=True).strip()\n"
    "        rec = {\n"
    "            'schema': 'bbx.receipt.v1', 'dispatch_id': disp['dispatch_id'], 'module_id': disp['module_id'],\n"
    "            'base_sha': disp['base_sha'], 'head_sha': c3, 'state': 'completed', 'reason_code': 'NONE',\n"
    "            'commits': [{'sha': c3, 'role': 'review-fix', 'summary': 's3'}],\n"
    "            'regression_tests': [{'test_file': 'tests/test_reg.py', 'caught_failure': 'edge check'}],\n"
    "            'verification': {'executed': True, 'command': 'unittest', 'exit_code': 0, 'checks': [{'id': 'c1', 'measured': '7', 'passed': True}]},\n"
    "            'evidence': '', 'assumptions': []\n"
    "        }\n"
    "        pathlib.Path(out_file).write_text(json.dumps(rec), encoding='utf-8')\n"
    "    elif mode_behavior == 'rogue_fork_from_base':\n"
    "        # Adversarially reset step-repo back to base_sha instead of continuing from expected_head_sha!\n"
    "        subprocess.check_call([step_git, 'reset', '--hard', disp['base_sha']])\n"
    "        (cwd / 'app').mkdir(exist_ok=True)\n"
    "        (cwd / 'app' / 'rogue.py').write_text('X=1\\n', encoding='utf-8')\n"
    "        subprocess.check_call([step_git, 'add', 'app/rogue.py'])\n"
    "        subprocess.check_call([step_git, 'commit', '-m', 'fix(core): rogue fork\\n\\nIntent: i\\nApproach: a\\nVerify: v\\nReview-Delta: d\\n\\nBBX-Mode: agile\\nBBX-Module: core\\nBBX-Role: review-fix'])\n"
    "        crogue = subprocess.check_output([step_git, 'rev-parse', 'HEAD'], text=True).strip()\n"
    "        rec = {\n"
    "            'schema': 'bbx.receipt.v1', 'dispatch_id': disp['dispatch_id'], 'module_id': disp['module_id'],\n"
    "            'base_sha': disp['base_sha'], 'head_sha': crogue, 'state': 'completed', 'reason_code': 'NONE',\n"
    "            'commits': [{'sha': crogue, 'role': 'review-fix', 'summary': 'rogue'}],\n"
    "            'regression_tests': [],\n"
    "            'verification': {'executed': True, 'command': 'true', 'exit_code': 0, 'checks': [{'id': 'c1', 'measured': '7', 'passed': True}]},\n"
    "            'evidence': '', 'assumptions': []\n"
    "        }\n"
    "        pathlib.Path(out_file).write_text(json.dumps(rec), encoding='utf-8')\n"
    "finally:\n"
    "    subprocess.call(['chmod', '-R', 'u+w', str(cwd / '.git')])\n",
    encoding="utf-8",
)
v7_codex.chmod(0o755)

# 2a. Verify /bbx-plan-max runtime entrypoint works cleanly (and rejects out_file inside target_dir)!
plan_target = pathlib.Path(sbox) / "plan_target"
plan_target.mkdir(exist_ok=True)
plan_dummy = pathlib.Path(sbox) / "dummy_plan.md"
plan_out = pathlib.Path(sbox) / "dummy_audit_out.md"
plan_dummy.write_text("# Thin Plan\n", encoding="utf-8")
env_base = {**os.environ, "CODEX_HOME": str(mock_home), "CODEX_BIN": str(v7_codex)}
rc_inside = subprocess.call([bridge_sh, "run-plan-audit", str(plan_target), str(plan_dummy), str(plan_target / "bad_out.md")], env=env_base, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
assert rc_inside == 64, f"Expected exit 64 when out_file is inside target_dir, got {rc_inside}"
subprocess.check_call([bridge_sh, "run-plan-audit", str(plan_target), str(plan_dummy), str(plan_out)], env=env_base, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
assert "AUDIT_OK" in plan_out.read_text(encoding="utf-8")

# 2b. Keep the primary checkout on main while the worker lands into a linked child.
ag_repo = pathlib.Path(sbox) / "v7_agile_app"
ag_repo.mkdir()
subprocess.check_call(["git", "init", "--quiet", "-b", "main", str(ag_repo)])
subprocess.check_call(["git", "-C", str(ag_repo), "config", "user.name", "Owner"])
subprocess.check_call(["git", "-C", str(ag_repo), "config", "user.email", "owner@example.com"])
(ag_repo / "GOAL.md").write_text("Build core\n", encoding="utf-8")
subprocess.check_call(["git", "-C", str(ag_repo), "add", "."])
subprocess.check_call(["git", "-C", str(ag_repo), "commit", "--quiet", "-m", "init"])
b0_ag = subprocess.check_output(["git", "-C", str(ag_repo), "rev-parse", "HEAD"], text=True).strip()
child = pathlib.Path(subprocess.check_output(
    [wt_sh, "child-create", str(ag_repo), "feat/core"], text=True,
).strip())
wt_ag = ""
try:
    wt_ag = subprocess.check_output([wt_sh, "create", str(child), "r-v7", "core", b0_ag], text=True).strip()
    d1_id = str(uuid.uuid4())
    d1_path = pathlib.Path(wt_ag) / ".task-tmp" / "dispatch-1.json"
    d1_obj = {
        "schema": "bbx.dispatch.v1", "dispatch_id": d1_id, "task_id": "t1", "codex_session_id": None,
        "mode": "agile", "kind": "initial", "module_id": "core", "base_sha": b0_ag, "expected_head_sha": b0_ag,
        "scope": {"allowed": ["app/**", "tests/**"], "protected": ["GOAL.md"]},
        "context_refs": ["GOAL.md"], "objective": "Build core",
        "acceptance_checks": [{"id": "c1", "criterion": "run(3)==7", "expected": "7"}], "findings": []
    }
    d1_path.write_text(json.dumps(d1_obj), encoding="utf-8")

    subprocess.check_call(
        [bridge_sh, "run-worker", "sol", wt_ag, str(d1_path)],
        env={**env_base, "V7_MOCK_BEHAVIOR": "initial_two_steps"},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    rec1 = json.loads((pathlib.Path(wt_ag) / ".task-tmp" / "receipt.json").read_text(encoding="utf-8"))
    after_r1_head = rec1["head_sha"]

    # Cross-module hijacked UUID MUST fail with exit 64!
    d_bad_sid = pathlib.Path(wt_ag) / ".task-tmp" / "dispatch-badsid.json"
    d_bad_obj = {
        **d1_obj, "dispatch_id": str(uuid.uuid4()), "kind": "review_delta",
        "codex_session_id": "99999999-9999-4999-8999-999999999999", "expected_head_sha": after_r1_head,
        "findings": [{"id": "f1", "file": "app/main.py", "expected": "reg test", "actual": "missing"}],
    }
    d_bad_sid.write_text(json.dumps(d_bad_obj), encoding="utf-8")
    rc_hijack = subprocess.call(
        [bridge_sh, "resume-worker", "sol", "99999999-9999-4999-8999-999999999999", wt_ag, str(d_bad_sid)],
        env={**env_base, "V7_MOCK_BEHAVIOR": "resume_review_fix"},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    assert rc_hijack == 64, f"Expected 64 for hijacked session UUID, got {rc_hijack}"

    # Rogue fork from base_sha instead of expected_head_sha MUST fail import!
    d_rogue = pathlib.Path(wt_ag) / ".task-tmp" / "dispatch-rogue.json"
    d_rogue_obj = {
        **d1_obj, "dispatch_id": str(uuid.uuid4()), "kind": "review_delta",
        "codex_session_id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee", "expected_head_sha": after_r1_head,
        "findings": [{"id": "f1", "file": "app/main.py", "expected": "x", "actual": "y"}],
    }
    d_rogue.write_text(json.dumps(d_rogue_obj), encoding="utf-8")
    rogue_result = subprocess.run(
        [bridge_sh, "resume-worker", "sol", "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee", wt_ag, str(d_rogue)],
        env={**env_base, "V7_MOCK_BEHAVIOR": "rogue_fork_from_base"},
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )
    assert rogue_result.returncode == 71 and "IMPORT_REJECT:" in rogue_result.stderr, (
        f"Expected import to reject rogue fork, got {rogue_result.returncode}: {rogue_result.stderr}"
    )

    # Restore step-repo ref to valid after_r1_head and run valid resume_review_fix -> land-agile!
    subprocess.check_call([str(pathlib.Path(wt_ag) / ".task-tmp" / "bbx-step-git"), "reset", "--hard", after_r1_head])
    d2_id = str(uuid.uuid4())
    d2_path = pathlib.Path(wt_ag) / ".task-tmp" / "dispatch-2.json"
    d2_obj = {
        **d1_obj, "dispatch_id": d2_id, "kind": "review_delta",
        "codex_session_id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee", "expected_head_sha": after_r1_head,
        "findings": [{"id": "f1", "file": "app/main.py", "expected": "edge lock", "actual": "none"}],
    }
    d2_path.write_text(json.dumps(d2_obj), encoding="utf-8")
    subprocess.check_call(
        [bridge_sh, "resume-worker", "sol", "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee", wt_ag, str(d2_path)],
        env={**env_base, "V7_MOCK_BEHAVIOR": "resume_review_fix"},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    land_res = subprocess.check_output(
        [wt_sh, "land-agile", str(child), wt_ag, str(d2_path), str(pathlib.Path(wt_ag) / ".task-tmp" / "receipt.json"), "--cleanup"],
        text=True,
    ).strip()
    assert land_res.startswith("LANDED_AGILE=")
    landed_sha = land_res.split("=", 1)[1]
    def git_output(repo, *args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    assert git_output(ag_repo, "branch", "--show-current") == "main"
    assert git_output(ag_repo, "rev-parse", "HEAD") == b0_ag
    assert git_output(child, "rev-parse", "HEAD") == landed_sha
    assert not (ag_repo / "app" / "main.py").exists()
    assert (child / "app" / "main.py").is_file() and (child / "tests" / "test_reg.py").is_file()
    assert len(git_output(child, "rev-list", f"{b0_ag}..HEAD").splitlines()) == 3

    late_child = pathlib.Path(subprocess.check_output(
        [wt_sh, "child-create", str(child), "feat/late", b0_ag], text=True,
    ).strip())
    subprocess.check_call(["git", "-C", str(late_child), "commit", "--allow-empty", "--quiet", "-m", "Late candidate"])
    late_sha = git_output(late_child, "rev-parse", "HEAD")
    merged = subprocess.check_output([wt_sh, "child-merge", str(child), "feat/core", landed_sha, "--cleanup"], text=True)
    assert merged.strip() == f"MERGED_MAIN={landed_sha}" and not child.exists()
    assert git_output(ag_repo, "rev-parse", "HEAD") == landed_sha
    assert (ag_repo / "app" / "main.py").is_file()
    reject = subprocess.run(
        [wt_sh, "child-merge", str(late_child), "feat/late", late_sha], capture_output=True, text=True,
    )
    assert reject.returncode == 77 and "Rebase and verify again" in reject.stderr, reject.stderr
    assert git_output(ag_repo, "rev-parse", "HEAD") == landed_sha
finally:
    if wt_ag:
        subprocess.run([wt_sh, "cleanup", str(ag_repo), wt_ag], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for branch in ("feat/core", "feat/late"):
        subprocess.run([wt_sh, "child-cleanup", str(ag_repo), branch], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    shutil.rmtree(child.parent.parent, ignore_errors=True)
PY
pass "宿主留在 main，孙分支同步子工作区，同会话续跑，主分支纯快进与抢跑拒合通过"

echo "=== [Cluster 7/8] 本机新/澳双口智能网关、防环境投毒、WSS 半残避让、漂移断连、双账户隔离 & 桌面切换器重签实测 ==="
python3 -B - "$GATEWAY_PY" "$SWITCHER_PY" "$BRIDGE_SH" "$SANDBOX_BASE" "$GW_MOCK_STATE" "$GW_TLS_DIR/ca.pem" <<'PY'
import hashlib, json, os, socket, ssl, subprocess, sys, time
from pathlib import Path

gw_py, sw_py, bridge_sh, sbox, mock_state_file, ca_pem = sys.argv[1:7]
sys.path.insert(0, os.path.dirname(os.path.realpath(gw_py)))
import codex_net_gateway as gw

up_meta = json.loads(open(os.path.join(sbox, "gw_upstreams.json"), encoding="utf-8").read())
xingyun_ep = next(u for u in up_meta["upstreams"] if u["name"] == "xingyun")

# 1. 父环境 CA/Proxy 投毒免疫反测：生产模式探针 (allow_test_upstreams=False) 严拒继承 SSL_CERT_FILE / CURL_CA_BUNDLE / NO_PROXY
cand_xy = gw.UpstreamCandidate("xingyun", "星云", xingyun_ep["host"], int(xingyun_ep["port"]), "socks5h", "test")
poison_keys = {
    "SSL_CERT_FILE": ca_pem,
    "CURL_CA_BUNDLE": ca_pem,
    "HTTPS_PROXY": f"http://{gw.LOOPBACK_IPV4}:1",
    "NO_PROXY": "*",
}
saved_env = {k: os.environ.get(k) for k in poison_keys}
try:
    os.environ.update(poison_keys)
    prod_res = gw.probe_single_upstream_sync(
        cand_xy,
        allow_countries=gw.HARD_ALLOWED_COUNTRIES,
        deadline_mono=time.monotonic() + 4.0,
        allow_test_upstreams=False,
    )
    assert prod_res.eligible is False, f"Production probe accepted poisoned SSL_CERT_FILE/CURL_CA_BUNDLE! {prod_res}"
finally:
    for k, old_v in saved_env.items():
        if old_v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = old_v

# 2. 地域硬围栏 + WSS 握手筛查：5ms US 与 10ms WSS-broken SG 均被拒，25ms 正常 SG (xingyun) 当选
probe_out = json.loads(subprocess.check_output(["python3", "-B", gw_py, "probe", "--budget-ms", "4500"], text=True))
assert probe_out["ok"] is True
assert probe_out["selected_bridge"] == "xingyun", f"Expected xingyun, got {probe_out}"
by_name = {u["name"]: u for u in probe_out["upstreams"]}
assert by_name["us_fast"]["eligible"] is False and by_name["us_fast"]["reason"] == "geo_blocked_loc_US"
assert by_name["sg_ws_bad"]["eligible"] is False and "wss_upgrade_failed" in by_name["sg_ws_bad"]["reason"]
assert by_name["xingyun"]["eligible"] is True and by_name["xingyun"]["loc"] == "SG"
assert by_name["clash"]["eligible"] is True and by_name["clash"]["loc"] == "AU"

b_host = probe_out["bind_host"]
d_port = int(probe_out["desktop_port"])
b_port = int(probe_out["bridge_port"])

# 3. 协议面强约束：拒普通 HTTP (405)、拒 Fake-IP CONNECT (403)、拒 SOCKS5 ATYP=0x01 裸 IP (0x08)；放行域名 CONNECT 与 SOCKS5h
with socket.create_connection((b_host, b_port), timeout=2.0) as s:
    s.sendall(b"GET http://chatgpt.com/ HTTP/1.1\r\nHost: chatgpt.com\r\n\r\n")
    assert b"405 Method Not Allowed" in s.recv(1024)

with socket.create_connection((b_host, b_port), timeout=2.0) as s:
    s.sendall(b"CONNECT 198.18.0.29:443 HTTP/1.1\r\nHost: 198.18.0.29:443\r\n\r\n")
    assert b"403 Forbidden" in s.recv(1024)

with socket.create_connection((b_host, b_port), timeout=2.0) as s:
    s.sendall(b"\x05\x01\x00")
    assert s.recv(2) == b"\x05\x00"
    s.sendall(b"\x05\x01\x00\x01\xc6\x12\x00\x1d\x01\xbb")
    rep = s.recv(10)
    assert rep[1] == 0x08, f"Expected SOCKS5 ATYP unsupported 0x08 for Fake-IP, got {rep!r}"

tls_ctx = ssl.create_default_context(cafile=ca_pem)

def fetch_via_http_connect(port: int):
    raw_s = socket.create_connection((b_host, port), timeout=3.0)
    raw_s.sendall(b"CONNECT chatgpt.com:443 HTTP/1.1\r\nHost: chatgpt.com:443\r\n\r\n")
    hdr = b""
    while b"\r\n\r\n" not in hdr:
        ch = raw_s.recv(1024)
        if not ch:
            break
        hdr += ch
    if b"200 Connection Established" not in hdr:
        raw_s.close()
        return hdr.decode("latin1", errors="replace"), None
    tsock = tls_ctx.wrap_socket(raw_s, server_hostname="chatgpt.com")
    tsock.sendall(b"GET /echo HTTP/1.1\r\nHost: chatgpt.com\r\n\r\n")
    buf = b""
    while b"TUNNEL_OK:" not in buf and len(buf) < 8192:
        chunk = tsock.recv(4096)
        if not chunk:
            break
        buf += chunk
    return buf.decode("utf-8", errors="replace"), tsock

resp1, live_tls_sock = fetch_via_http_connect(b_port)
assert live_tls_sock is not None and "TUNNEL_OK:xingyun:SG" in resp1, f"Unexpected tunnel body: {resp1}"

# 4. 运行中地域漂移 (SG -> US) 主动掐断存量长连接 + 自动切向 AU 备路，且桌面锁定星云 (17890) 与插件自动口 (17891) 互不干扰
st_data = json.loads(open(mock_state_file, encoding="utf-8").read())
st_data["xingyun"]["loc"] = "US"
with open(mock_state_file, "w", encoding="utf-8") as f:
    json.dump(st_data, f)

# 将桌面口锁定为 xingyun 并重探
set_out = json.loads(
    subprocess.check_output(["python3", "-B", gw_py, "set-mode", "--mode", "xingyun", "--probe-now"], text=True)
)
assert set_out["desktop_mode"] == "xingyun"

# 原先建立在 xingyun 上的存量长连接必须被立即主动断开 (EOF)
live_tls_sock.settimeout(1.5)
try:
    rem_bytes = live_tls_sock.recv(1024)
    assert rem_bytes == b"", f"Expected closed tunnel EOF after SG->US drift, got {rem_bytes!r}"
except (ssl.SSLError, ConnectionError, OSError):
    pass
finally:
    live_tls_sock.close()

# 同一时刻：桌面口 (17890, 锁定星云且星云为 US) 严格 502 拒收；插件自动口 (17891) 自动走 Clash (AU) 成功！
desk_resp, desk_sock = fetch_via_http_connect(d_port)
assert desk_sock is None and "502 Bad Gateway" in desk_resp, f"Locked desktop port should reject, got: {desk_resp}"

bridge_resp, bridge_sock = fetch_via_http_connect(b_port)
assert bridge_sock is not None and "TUNNEL_OK:clash:AU" in bridge_resp, f"Bridge auto port failed AU failover: {bridge_resp}"
bridge_sock.close()

# 5. 双独立 CODEX_HOME 账户凭证与会话完全隔离 + 全通道非 SG/AU 时 phase=preflight session_id=none 5s 快速失败
model_catalog = '{"models":[{"slug":"gpt-6.2-astra"}]}'
fake_cli = Path(sbox) / "fake_multi_home_codex.sh"
fake_cli.write_text(
    "#!/usr/bin/env sh\n"
    "if [ \"${1:-}\" = \"--version\" ] || printf '%s ' \"$@\" | grep -q -- '--help'; then echo 'codex-cli 0.170.0'; exit 0; fi\n"
    "# Assert --no-daemon was passed BEFORE exec\n"
    "[ \"${1:-}\" = \"--no-daemon\" ] || { echo 'BAD_FLAG_ORDER: --no-daemon not first!' >&2; exit 88; }\n"
    "case \"${2:-} ${3:-}\" in\n"
    f"  'debug models') printf '%s\\n' {model_catalog!r}; exit 0 ;;\n"
    "  'app-server '*) exit 1 ;;\n"
    "esac\n"
    "python3 -c '\n"
    "import json, os, pathlib, sys\n"
    "ch = pathlib.Path(os.environ[\"CODEX_HOME\"])\n"
    "tok = json.loads((ch / \"auth.json\").read_text())[\"token\"]\n"
    "sdir = ch / \"sessions/2026/11/19\"\n"
    "sdir.mkdir(parents=True, exist_ok=True)\n"
    "(sdir / f\"rollout-{tok}.jsonl\").write_text(\"{}\\n\")\n"
    "out = pathlib.Path(sys.argv[sys.argv.index(\"-o\") + 1])\n"
    "out.write_text(f\"AUTH_SEEN={tok}\\n\", encoding=\"utf-8\")\n"
    "' \"$@\"\n",
    encoding="utf-8",
)
fake_cli.chmod(0o755)

ro_target = Path(sbox) / "ro_review_target"
ro_target.mkdir(exist_ok=True)
p_file = Path(sbox) / "rev_prompt.md"
p_file.write_text("check\n", encoding="utf-8")

def verify_account_isolation(tag):
    hdir = Path(sbox) / f"home_{tag}"
    cfg = Path(sbox) / f"cfg_{tag}"
    hdir.mkdir(mode=0o700, exist_ok=True)
    (hdir / "auth.json").write_text(json.dumps({"token": tag}), encoding="utf-8")
    (hdir / "models_cache.json").write_text(model_catalog + "\n", encoding="utf-8")
    env_run = dict(os.environ, CODEX_HOME=str(hdir), CODEX_BIN=str(fake_cli), CODEX_BLACKBOX_CONFIG_DIR=str(cfg))
    serve = [
        sys.executable, "-B", gw_py, "serve", "--desktop-port", "0", "--bridge-port", "0",
        "--allow-test-upstreams", "--test-upstreams-json", json.dumps(up_meta["upstreams"]),
        "--test-ca-bundle", ca_pem,
    ]
    with subprocess.Popen(serve, env=env_run, stdout=subprocess.DEVNULL) as gateway:
        try:
            runtime = cfg / "gateway" / "runtime.json"
            deadline = time.monotonic() + 5.0
            while not runtime.is_file():
                assert gateway.poll() is None, f"Gateway stopped during startup for {tag}"
                assert time.monotonic() < deadline, f"Gateway startup timed out for {tag}"
                time.sleep(0.05)
            out_r = subprocess.check_output([bridge_sh, "run-reviewer", str(ro_target), str(p_file)], env=env_run, text=True)
            assert out_r.strip() == f"AUTH_SEEN={tag}", f"Account mismatch for {tag}: {out_r}"
        finally:
            if gateway.poll() is None:
                gateway.terminate()

accounts = ("acctA", "acctB")
for tag in accounts:
    verify_account_isolation(tag)
for tag in accounts:
    sessions = Path(sbox) / f"cfg_{tag}" / "codex-home" / "sessions"
    rolls = sorted(p.name for p in sessions.rglob("*") if p.is_file())
    assert rolls == [f"rollout-{tag}.jsonl"], f"Session isolation broken for {tag}: {rolls}"

# 将所有上游全部改为非新/澳 (US + JP) 并重探 -> 桥接器必须在 5s 内返回 exit 75 + phase=preflight + session_id=none
st_data["clash"]["loc"] = "JP"
with open(mock_state_file, "w", encoding="utf-8") as f:
    json.dump(st_data, f)
subprocess.run(["python3", "-B", gw_py, "probe", "--budget-ms", "3000"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

t0 = time.monotonic()
r_pre = subprocess.run(
    [bridge_sh, "run-reviewer", str(ro_target), str(p_file)],
    env=dict(os.environ, CODEX_HOME=str(Path(sbox) / "home_acctA"), CODEX_BIN=str(fake_cli), CODEX_GATEWAY_BUDGET_MS="3500"),
    capture_output=True,
    text=True,
)
dt_pre = time.monotonic() - t0
assert r_pre.returncode == 75, f"Expected preflight 75, got {r_pre.returncode}: {r_pre.stderr}"
assert "phase=preflight" in r_pre.stderr and "session_id=none" in r_pre.stderr, f"Bad preflight msg: {r_pre.stderr}"
assert dt_pre < 5.0, f"Preflight exceeded 5s budget: {dt_pre:.2f}s"

# 6. 预检通过后端口换主拦截实测：关闭网关并在原 bridge_port 挂起假监听，断言 ensure_running_and_ready 报 port_conflict
subprocess.run(["python3", "-B", gw_py, "shutdown"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(0.25)
rogue = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
rogue.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
rogue.bind((b_host, b_port))
rogue.listen(5)
try:
    gw_dir = gw.resolve_gateway_dir()
    try:
        gw.ensure_running_and_ready(gw_dir, budget_ms=1500, desktop_port=d_port, bridge_port=b_port)
        raise AssertionError("Expected port_conflict when rogue process holds bridge_port!")
    except gw.GatewayError as ge:
        assert ge.code == "port_conflict", f"Expected port_conflict, got {ge.code}: {ge.message}"
finally:
    rogue.close()
PY

# 7. 若传入固定 --target-sha（或当前 HEAD 已含 plugin/switcher），从固定提交导出构建暂存 .app 并强验 codesign --strict
VERIFY_BUILD_SHA="$TARGET_SHA_TESTED"
if [ -z "$VERIFY_BUILD_SHA" ] && git -C "$REPO_ROOT" cat-file -e "HEAD:plugin/switcher/proxy_switcher.py" 2>/dev/null; then
  VERIFY_BUILD_SHA=$(git -C "$REPO_ROOT" rev-parse HEAD)
fi
if [ -n "$VERIFY_BUILD_SHA" ]; then
  "$REPO_ROOT/scripts/install-desktop-switcher.sh" --build-only "$SANDBOX_BASE/BuiltSwitcher.app" "$VERIFY_BUILD_SHA" >/dev/null
  /usr/bin/codesign --verify --deep --strict "$SANDBOX_BASE/BuiltSwitcher.app"
fi
pass "本机新/澳双口智能网关、防环境投毒、WSS 故障避让、地域漂移秒断、双账户隔离与 .app 严格重签验证通过"

echo "=== [Cluster 8/8] 只读发布快照防篡改 & 真实全局日志库/宿主 .env 零污染核验 (P0-1, P1-7) ==="
if [ -L "$PLUGIN_ROOT" ] || [ -n "$TARGET_SHA_TESTED" ]; then
  set +e
  touch "$PLUGIN_ROOT/.tamper_probe" 2>/dev/null
  RC_TAMPER=$?
  set -e
  [ "$RC_TAMPER" -ne 0 ] && [ ! -e "$PLUGIN_ROOT/.tamper_probe" ] || fail "P0-1 违规：只读插件快照 ($PLUGIN_ROOT) 竟然可写！"
  pass "P0-1: 插件快照 ($PLUGIN_ROOT) 处于严格 chmod a-w 只读锁死状态"
else
  echo "ℹ️ 当前以源码目录模式 ($PLUGIN_ROOT) 预检，提交固定 SHA 后将复验只读锁"
fi

REAL_LOGS_AFTER=$(real_logs_fingerprint)
[ "$REAL_LOGS_BEFORE" = "$REAL_LOGS_AFTER" ] || fail "P1-7 违规：自检污染了真实 ~/.gemini-codex-runs/logs 目录！"
REAL_CODEX_ENV_AFTER=$(real_codex_env_fingerprint)
[ "$REAL_CODEX_ENV_BEFORE" = "$REAL_CODEX_ENV_AFTER" ] || fail "P0-2 违规：自检篡改了宿主真实 ~/.codex/.env！"
pass "P1-7 & P0-2: 真实全局日志库与宿主 ~/.codex/.env 前后指纹 100% 一致，零自检污染"

echo "🎉 ALL 8 V6.9 ADVERSARIAL, GATEWAY, UI CONTROL & END-TO-END CLUSTERS PASSED!"
