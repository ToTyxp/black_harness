"""Offline V7.1 contract tests using a multiplexed app-server subprocess."""

import json
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from unittest.mock import patch

if __package__:
    from .test_v71_prompt_and_schemas import BASE_SHA, legacy_dispatch, legacy_receipt
else:
    from test_v71_prompt_and_schemas import BASE_SHA, legacy_dispatch, legacy_receipt

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugin"
RUNTIME = PLUGIN / "runtime"
sys.path.insert(0, str(RUNTIME))

from bbx_hook_events import classify_bridge_outcome, classify_post_tool
from bbx_pool_bridge import record
from bbx_pool_home import prepare_home, worker_tmpdir
from bbx_pool_policy import ApprovalPolicy, operation
from bbx_pool_turn import Turn
from telemetry_store import to_outbound_allowlist_record

POOL_LAUNCHER = """
from contextlib import suppress
import importlib.util
import os
from pathlib import Path
import sys
import tempfile

real_pool = Path(os.environ["TEST_REAL_POOL"])
sys.path.insert(0, str(real_pool.parent))
sys.path.insert(0, os.environ["TEST_FIXTURES"])
from pool_transport_fixture import install

spec = importlib.util.spec_from_file_location("fixture_broker", real_pool)
pool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pool)
pool.__file__ = __file__
install(pool)
transport_root = Path(os.environ["TMPDIR_HOST"])

def fixture_socket_location(config):
    # The file transport can keep its endpoint under the test's temporary root.
    directory = tempfile.mkdtemp(prefix="bbx-pool-", dir=transport_root)
    return Path(directory) / pool.SOCKET_NAME

def fixture_remove_socket(path, config):
    if path.parent.parent == transport_root and path.name == pool.SOCKET_NAME:
        path.unlink(missing_ok=True)
        with suppress(FileNotFoundError):
            path.parent.rmdir()

pool.socket_location = fixture_socket_location
pool.remove_socket = fixture_remove_socket
control = pool.control

if __name__ == "__main__":
    sys.exit(pool.main())
"""
APPROVAL = "item/commandExecution/requestApproval"
PERMISSIONS = "item/permissions/requestApproval"
STREAM = "intermediate command output\n" * 500
FAKE_CODEX = r'''#!/usr/bin/env python3
import json, os, sys, uuid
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
    print(json.dumps({"type": "thread.started", "thread_id": str(uuid.uuid4())}))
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
        elif text.startswith("permissions "):
            approval(ctx, "item/permissions/requestApproval", permissions=json.loads(text.removeprefix("permissions ")))
        elif text.startswith("compact"):
            count = int(text.split()[-1])
            for num in range(count):
                item = {"type":"contextCompaction", "id":f"compact-{num}"}
                note("item/started", ctx, item=item)
                note("thread/compacted", ctx)
                note("item/completed", ctx, item=item)
            if count == 1:
                finish(ctx)
        elif "bbx.dispatch.v1" in text:
            assert params["outputSchema"]["type"] == "object"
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
        if request_method == "item/permissions/requestApproval":
            ctx["final"] = json.dumps(result)
        else:
            ctx["final"] = "accepted" if result.get("decision") == "accept" else "denied"
        finish(ctx)
'''


class TestTurnMetrics(unittest.TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch("bbx_pool_turn.time"))
        self.clock.monotonic.return_value = 10
        self.turn = Turn(None, ROOT, {"cwd": ROOT, "role": "sol", "prompt": "Run checks"})
        self.turn.turn_id = "turn"

    def notify(self, at, method, **params):
        self.clock.monotonic.return_value = at
        self.turn.handle({"method": method, "params": {"turnId": self.turn.turn_id, **params}})

    def test_throughput_excludes_overlapping_and_replayed_command_intervals(self):
        first, second, third = (
            {"id": item_id, "type": "commandExecution"} for item_id in ("first", "second", "third")
        )
        self.notify(11, "item/started", item=first)
        self.notify(12, "item/started", item=second)
        self.notify(14, "item/completed", item=first)
        self.notify(15, "item/completed", item=second)
        self.notify(16, "item/started", item=third)
        self.notify(17, "thread/tokenUsage/updated", tokenUsage={"last": {"outputTokens": 30}})
        self.notify(17, "turn/completed", turn={
            "id": self.turn.turn_id, "status": "completed", "items": [first, second, third],
        })
        self.clock.monotonic.return_value = 20
        result = self.turn.result()

        self.assertEqual(result["duration_ms"], 10_000)
        self.assertEqual(result["metrics"]["tok_per_sec"], 6.0)

    def test_throughput_floors_generation_time_when_command_fills_turn(self):
        item = {"id": "command", "type": "commandExecution"}
        self.notify(10, "item/started", item=item)
        self.notify(12, "item/completed", item=item)
        self.notify(12, "thread/tokenUsage/updated", tokenUsage={"last": {"outputTokens": 2}})
        result = self.turn.result()

        self.assertEqual(result["duration_ms"], 2_000)
        self.assertEqual(result["metrics"]["tok_per_sec"], 2_000.0)


class TestPoolAndProbes(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="bbx-pool-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.config = self.root / ("config-" + "long" * 20)
        self.config.mkdir(mode=0o700)
        self.target = self.root / "wt-worker"
        self.target.mkdir()
        self.host_repo = self.root / "host-repo"
        self.host_repo.mkdir()
        self.reader_target = self.root / "review-target"
        self.reader_target.mkdir()
        self.source = self.root / "source"
        self.source.mkdir()
        self.fake = self.root / "mock-codex"
        self.fake.write_text(FAKE_CODEX)
        self.fake.chmod(0o700)
        self.cache = self.source / "models_cache.json"
        self.cache.write_text(json.dumps({"models": [{
            "slug": "gpt-6.2-sol", "input_modalities": ["text", "image"],
            "include_skills_usage_instructions": True, "include_plugin_usage_instructions": True,
            "include_apps_usage_instructions": True, "additional_speed_tiers": ["ultrafast", "fast"],
        }]}))
        self.gateway = {
            "bind_host": socket.gethostbyname("localhost"), "bridge_port": 1, "desktop_port": 2, "desktop_mode": "auto",
        }
        self.reg = self.root / "worker-meta.json"
        self.reg.write_text("{}")
        self.env = dict(
            os.environ, CODEX_BIN=str(self.fake), CODEX_HOME=str(self.source),
            TMPDIR=str(self.root), TMPDIR_HOST=str(self.root),
            CODEX_BLACKBOX_CONFIG_DIR=str(self.config), CODEX_BLACKBOX_LOG_DIR=str(self.root / "logs"),
            FAKE_ROOT=str(self.root), CODEX_MAX_WALL_SEC="5", CODEX_IDLE_TIMEOUT_SEC="3",
            TEST_WT_META=json.dumps({"repo_real": str(self.host_repo), "common_git": str(self.root),
                                     "module_id": "orders", "k_sha": BASE_SHA, "meta_file": str(self.reg)}),
            TEST_GATEWAY=json.dumps(self.gateway),
        )
        fixture_plugin = self.root / "plugin"
        runtime = fixture_plugin / "runtime"
        runtime.mkdir(parents=True)
        self.pool_script = runtime / "bbx_codex_pool.py"
        for path in RUNTIME.glob("*.py"):
            if path.name in ("bbx_pool_bridge.py", "bbx_exec_supervisor.py"):
                shutil.copyfile(path, runtime / path.name)
            elif path.name != self.pool_script.name:
                (runtime / path.name).symlink_to(path)
        self.native_transport = self.check_socket_bind()
        if self.native_transport:
            self.pool_script.symlink_to(RUNTIME / self.pool_script.name)
        else:
            self.pool_script.write_text(POOL_LAUNCHER)
            self.env.update(TEST_REAL_POOL=str(RUNTIME / self.pool_script.name),
                            TEST_FIXTURES=str(Path(__file__).resolve().parent),
                            TEST_POOL_INBOX=str(self.root / "inbox"))
        for name in ("scripts", "schemas"):
            (fixture_plugin / name).symlink_to(PLUGIN / name)
        gateway = self.root / "mock-gateway.py"
        gateway.write_text(
            'import os\nfrom pathlib import Path\nroot = Path(os.environ["FAKE_ROOT"])\n'
            '(root / "gateway-health").touch()\nprint(os.environ["TEST_GATEWAY"])\n'
            'raise SystemExit(1 if (root / "gateway-unhealthy").exists() else 0)\n'
        )
        self.bridge = runtime / "codex-bridge.sh"
        source = (RUNTIME / self.bridge.name).read_text()
        injection = '''
GATEWAY_PY="$(dirname "$SCRIPT_DIR")/../mock-gateway.py"
resolve_verified_wt_meta() { printf '%s\\n' "$TEST_WT_META"; }
'''
        self.bridge.write_text(source.replace('\ncase "$MODE" in\n', injection + '\ncase "$MODE" in\n', 1))
        self.addCleanup(self.stop_pool)

    def check_socket_bind(self):
        try:
            with tempfile.TemporaryDirectory(prefix="bbx-sock-", dir="/tmp") as directory:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as test:
                    test.bind(str(Path(directory) / "probe.sock"))
            return True
        except OSError:
            return False

    def pool_command(self, *args, **kwargs):
        return subprocess.run([sys.executable, "-B", str(self.pool_script), *args],
                              env=self.env, text=True, capture_output=True, timeout=28, **kwargs)

    def stop_pool(self):
        self.pool_command("stop", "--wait", "5")

    def task(self, text):
        with tempfile.NamedTemporaryFile(dir=self.root, suffix=".md", mode="w", delete=False) as prompt:
            prompt.write(text)
        return prompt.name

    def bridge_command(self, *args):
        return subprocess.run(["sh", str(self.bridge), *map(str, args)], env=self.env,
                              text=True, capture_output=True, timeout=28)

    def worker(self, text, session="", tier="sol"):
        args = ("resume-worker", tier, session) if session else ("run-worker", tier)
        return self.bridge_command(*args, self.target, self.task(text))

    def rpc(self, method):
        return [message for line in (self.root / "rpc.jsonl").read_text().splitlines()
                if (message := json.loads(line)).get("method") == method]

    def stats(self):
        result = self.bridge_command("probe", "--stats")
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def session(self):
        return json.loads(self.reg.read_text())["codex_session_id"]

    def test_sterile_home_catalog_and_matching_gateway_env(self):
        from bbx_pool_home import clean_gateway_proxy_env

        for name in ("skills", "memories", "sessions"):
            (self.source / name).mkdir()
        for name in ("auth.json", "version.json", "config.toml"):
            (self.source / name).write_text("{}")
        proxy = clean_gateway_proxy_env(self.gateway["bind_host"], self.gateway["bridge_port"])
        (self.source / ".env").write_text("".join(f"{k}={v}\n" for k, v in proxy.items()))
        source_sessions = self.source / "sessions"
        (source_sessions / "personal-session").touch()
        result = self.worker("stream")
        self.assertEqual(result.returncode, 0, result.stderr)
        home = self.config / "codex-home"
        self.assertTrue((home / "sessions").is_dir())
        self.assertFalse((home / "sessions").is_symlink())
        self.assertFalse((home / "sessions" / "personal-session").exists())
        self.assertTrue((home / "auth.json").is_file())
        self.assertFalse((home / "auth.json").is_symlink())
        self.assertTrue((home / "version.json").is_file())
        for name in ("skills", "memories", "models_cache.json"):
            self.assertFalse((home / name).exists())
        model = json.loads((home / "catalog_sanitized.json").read_text())["models"][0]
        self.assertEqual(model["input_modalities"], ["text"])
        self.assertEqual(model["additional_speed_tiers"], ["ultrafast", "fast"])
        self.assertEqual([value for key, value in model.items() if key.startswith("include_")], [False] * 3)
        config = tomllib.loads((home / "config.toml").read_text())
        self.assertEqual(config["default_permissions"], "bbx_isolated")
        self.assertEqual(config["shell_environment_policy"], {"inherit": "core"})
        self.assertEqual(config["agents"], {"max_depth": 1, "max_threads": 3})
        filesystem = config["permissions"]["bbx_isolated"]["filesystem"]
        self.assertEqual(filesystem["~/.codex"], "none")
        self.assertEqual(filesystem["~/.gemini/antigravity"], "none")
        self.assertEqual((home / ".env").read_text(), (self.source / ".env").read_text())

    def test_stale_catalog_schedules_one_background_refresh(self):
        old = time.time() - 7 * 60 * 60
        os.utime(self.cache, (old, old))
        with patch.dict(os.environ, self.env):
            home = prepare_home(self.config, self.source, str(self.fake), self.gateway)
            stamp = (self.config / "catalog_refresh_attempt").stat().st_mtime_ns
            prepare_home(self.config, self.source, str(self.fake), self.gateway)
        self.assertEqual((self.config / "catalog_refresh_attempt").stat().st_mtime_ns, stamp)
        deadline = time.monotonic() + 5
        while not (home / "catalog_refreshed.json").exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue((home / "catalog_refreshed.json").is_file())

    def test_multiplex_tiers_silence_and_probe_metrics(self):
        first = self.worker("stream")
        self.assertEqual((first.returncode, first.stdout), (0, "final stream"), first.stderr)
        self.assertNotIn("intermediate", first.stderr)
        jobs = []
        try:
            for args in (
                ("run-worker", "astra", self.target, self.task("paired astra")),
                ("run-reviewer", "--effort", "medium", self.reader_target, self.task("paired review")),
            ):
                jobs.append(subprocess.Popen(["sh", str(self.bridge), *map(str, args)], env=self.env,
                                             text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE))
            results = [job.communicate(timeout=12) for job in jobs]
        finally:
            for job in jobs:
                if job.poll() is None:
                    job.kill()
                    job.communicate()
        self.assertEqual([job.returncode for job in jobs], [0, 0], results)
        self.assertEqual([output for output, _ in results], ["final paired astra", "final paired review"])
        self.assertTrue(all("intermediate" not in error for _, error in results))
        self.assertEqual(len(self.rpc("initialize")), 1)
        starts = [entry["params"] for entry in self.rpc("thread/start")]
        sol = next(item for item in starts if item["model"] == "gpt-6.2-sol")
        astra = next(item for item in starts if item["model"] == "gpt-6.2-astra" and item["approvalPolicy"] == "on-request")
        review = next(item for item in starts if item["approvalPolicy"] == "never")
        self.assertEqual((sol["serviceTier"], sol["permissions"]), ("ultrafast", "bbx_isolated"))
        self.assertEqual((astra["serviceTier"], astra["config"]["model_reasoning_effort"]), ("fast", "max"))
        tmp = self.target / ".task-tmp" / ".tmp"
        for worker in (sol, astra):
            self.assertEqual(worker["approvalPolicy"], "on-request")
            self.assertEqual(worker["config"]["shell_environment_policy"], {"set": {"TMPDIR": str(tmp)}})
        self.assertEqual(stat.S_IMODE(tmp.stat().st_mode), 0o700)
        self.assertEqual(review["permissions"], "bbx_readonly")
        self.assertEqual(review["config"], {"model_reasoning_effort": "medium", "project_doc_max_bytes": 0})
        self.assertIn("BBX V7.2", sol["developerInstructions"])
        self.assertIn("严格复用既有依赖，未获派工明示不新增外部包", sol["developerInstructions"])
        self.assertIn("只读", review["developerInstructions"])
        self.assertTrue(all(msg["params"]["input"][0]["type"] == "text" for msg in self.rpc("turn/start")))
        stats = self.stats()
        self.assertEqual(stats["pool_hits"], 2)
        self.assertEqual(stats["suppressed_output_bytes"], len(STREAM.encode()))
        self.assertEqual(stats["output_tokens"], 42)
        self.assertEqual(stats["subagent_spawns"], 1)
        self.assertTrue(all(run["metrics"]["spawn_ms"] < 50 for run in stats["samples"]), stats)
        self.assertNotIn(str(self.root), json.dumps(stats))
        state = json.loads((self.config / "pool_state.json").read_text())
        path = Path(state["socket_path"])
        if self.native_transport:
            self.assertLessEqual(len(os.fsencode(path)), 90)
            self.assertTrue(stat.S_ISSOCK(path.stat().st_mode))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertNotEqual(path.parent, self.config)
        review_turn = next(msg["params"] for msg in self.rpc("turn/start")
                           if msg["params"]["input"][0]["text"] == "paired review")
        resumed = self.bridge_command("resume-reviewer", review_turn["threadId"], self.reader_target,
                                      self.task("review again"))
        self.assertEqual((resumed.returncode, resumed.stdout), (0, "final review again"), resumed.stderr)
        resume = self.rpc("thread/resume")[-1]["params"]
        self.assertEqual((resume["permissions"], resume["approvalPolicy"]), ("bbx_readonly", "never"))
        self.assertEqual(resume["config"], review["config"])
        self.assertFalse((self.reader_target / ".task-tmp").exists())

    def test_approval_allows_non_red_workers_and_denies_red_or_reader(self):
        tmp = self.target / ".task-tmp" / ".tmp"
        first = self.worker("approval python3 lint.py")
        self.assertEqual((first.returncode, first.stdout), (0, "accepted"), first.stderr)
        sid = self.session()
        for command in ("python3 -m unittest", "rm -rf build/test-output"):
            with self.subTest(command=command):
                result = self.worker("approval " + command, sid)
                self.assertEqual((result.returncode, result.stdout), (0, "accepted"), result.stderr)
        red_commands = (
            "git push origin main", "sudo true", f"cat {self.host_repo}/settings",
            "cat ../wt-other/file.txt", f"rm -rf {self.root}/outside", 'rm -rf "$HOME/foo"',
        )
        for command in red_commands:
            with self.subTest(command=command):
                result = self.worker("approval " + command, sid)
                self.assertEqual((result.returncode, result.stdout), (0, "denied"), result.stderr)
        reviewer = self.bridge_command("run-reviewer", self.reader_target, self.task("approval cat file.txt"))
        self.assertEqual((reviewer.returncode, reviewer.stdout), (0, "denied"), reviewer.stderr)
        stats = self.stats()
        self.assertEqual(stats["approval_green"], 3)
        self.assertEqual(stats["approval_red"], len(red_commands) + 1)
        self.assertFalse(self.rpc("turn/interrupt"))
        resume = self.rpc("thread/resume")[-1]["params"]
        self.assertEqual((resume["permissions"], resume["approvalPolicy"]), ("bbx_isolated", "on-request"))
        self.assertEqual(resume["config"]["shell_environment_policy"], {"set": {"TMPDIR": str(tmp)}})

    def test_permissions_request_returns_requested_non_red_permissions(self):
        allowed = {"network": {"enabled": True}, "fileSystem": {"write": [str(self.target / "output")]}}
        cases = (
            (allowed, allowed),
            ({"fileSystem": {"read": [str(self.host_repo / "README.md")]}}, {}),
            ({"fileSystem": {"entries": [{"path": {"type": "path", "path": str(self.target / ".git")},
                                         "access": "read"}]}}, {}),
        )
        for requested, expected in cases:
            with self.subTest(requested=requested):
                result = self.worker("permissions " + json.dumps(requested))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {"permissions": expected})
        reviewer = self.bridge_command("run-reviewer", self.reader_target, self.task("permissions " + json.dumps(allowed)))
        self.assertEqual(reviewer.returncode, 0, reviewer.stderr)
        self.assertEqual(json.loads(reviewer.stdout), {"permissions": {}})
        stats = self.stats()
        self.assertEqual((stats["approval_green"], stats["approval_red"]), (1, 3))

    def test_legacy_pending_session_resumes_in_pool_and_fallback(self):
        first = self.worker("hello")
        self.assertEqual(first.returncode, 0, first.stderr)
        sid = self.session()
        state = self.config / "pool-sessions" / f"{sid}.json"
        original = json.loads(state.read_text())
        legacy = {**original, "pending": {"request_id": "old"}, "grant": {"decision": "deny"}}
        state.write_text(json.dumps(legacy))
        resumed = self.worker("approval python3 lint.py", sid)
        self.assertEqual((resumed.returncode, resumed.stdout), (0, "accepted"), resumed.stderr)
        self.assertEqual(json.loads(state.read_text()), original)

        state.write_text(json.dumps(legacy))
        self.stop_pool()
        (self.root / "rpc-disabled").touch()
        tmp = self.target / ".task-tmp" / ".tmp"
        tmp.rmdir()
        resumed = self.worker("hello", sid)
        self.assertEqual((resumed.returncode, resumed.stdout), (0, "fallback-final"), resumed.stderr)
        argv = json.loads((self.root / "exec_args.json").read_text())
        self.assertIn("resume", argv)
        self.assertIn(sid, argv)
        self.assertIn("shell_environment_policy.set.TMPDIR=" + json.dumps(str(tmp)), argv)
        self.assertEqual(stat.S_IMODE(tmp.stat().st_mode), 0o700)

    def test_review_delta_probe_stats_checks_health_and_projects_pool(self):
        cold = self.stats()
        self.assertEqual(cold["health"], {"cli": True, "gateway": True})
        self.assertEqual(cold["pool"], {"running": False, "stopping": False, "active_turns": 0, "pid": None})
        self.assertTrue((self.root / "gateway-health").exists())
        self.assertEqual((self.root / "cli-health").read_text().splitlines(), ["--version", "--help"])
        self.assertEqual(self.worker("stream").returncode, 0)
        warm = self.stats()
        daemon = json.loads(self.pool_command("status").stdout)
        self.assertEqual(warm["pool"], {key: daemon[key] for key in ("running", "stopping", "active_turns", "pid")})
        self.assertNotIn(str(self.root), json.dumps(warm))
        for name in ("cli-unhealthy", "gateway-unhealthy"):
            marker = self.root / name
            marker.touch()
            result = self.bridge_command("probe", "--stats")
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            marker.unlink()

    def test_policy_reloads_deny_roots_and_checks_destructive_rm_targets(self):
        self.enterContext(patch("bbx_pool_policy.Path.home", return_value=self.root / "home"))
        policy = ApprovalPolicy(self.config, self.target, self.host_repo, False)
        cwd = str(self.target)
        outside = self.root / "cache"
        outside.mkdir()
        cmd = operation(APPROVAL, {"command": f"cat {outside}/index"}, cwd)
        self.assertEqual(policy.classify(cmd), "green")
        settings = self.config / "approval_policy.json"
        settings.write_text(json.dumps({"deny_roots": [str(outside)]}))
        self.assertEqual(policy.classify(cmd), "red")
        net = operation(PERMISSIONS, {"permissions": {"network": {"enabled": True}}}, cwd)
        self.assertEqual(policy.classify(net), "green")
        sibling = self.root / "wt-other"
        sibling.mkdir()
        with patch.dict(os.environ, CODEX_BLACKBOX_LOG_DIR=str(self.root / "logs")):
            for command in (
                f"cat {sibling}/x", "cat .git/config", "cat ~/.aws/credentials",
                f"cat {self.config}/config.toml", f"cat {self.root}/logs/events.jsonl",
                "rm -rf /", "rm -rf ~", 'rm -rf "$HOME"', "rm -rf ../escape", "rm -rf .",
                f"rm -rf {self.target}", "rm -rf -- -folder/../../escape",
                ["sh", "-lc", "rm -rf ../escape"], "true && /bin/rm -rf ../escape",
                "env -i rm -rf ../escape", "cd .. && rm -rf child",
            ):
                with self.subTest(command=command):
                    self.assertEqual(policy.classify(operation(APPROVAL, {"command": command}, cwd)), "red")
        self.assertEqual(policy.classify(operation(APPROVAL, {"command": "rm -rf -- -folder"}, cwd)), "green")

    def test_worker_tmpdir_rejects_symlinks_at_both_levels(self):
        scratch = self.target / ".task-tmp"
        scratch.symlink_to(self.reader_target, target_is_directory=True)
        with self.assertRaises(OSError):
            worker_tmpdir(self.target)
        self.assertFalse((self.reader_target / ".tmp").exists())
        scratch.unlink()
        scratch.mkdir()
        (scratch / ".tmp").symlink_to(self.reader_target, target_is_directory=True)
        with self.assertRaises(OSError):
            worker_tmpdir(self.target)

    def test_rm_policy_checks_wrapped_commands(self):
        self.enterContext(patch("bbx_pool_policy.Path.home", return_value=self.root / "home"))
        policy = ApprovalPolicy(self.config, self.target, self.host_repo, False)
        red_commands = (
            "env -u FOO rm -rf ../escape",
            "env --unset=FOO rm -rf ../escape",
            "env --unset FOO rm -rf ../escape",
            "env -C .. rm -rf escape",
            "env --chdir=.. sh -c 'rm -rf escape'",
            "command -p rm -rf ../escape",
            "command -- rm -rf ../escape",
            "exec -cl -- rm -rf ../escape",
            "exec -ca label rm -rf ../escape",
            "sh -c -- 'rm -rf ../escape'",
            "sh -o errexit -c 'rm -rf ../escape'",
            "bash -o errexit -c 'rm -rf ../escape'",
            "zsh -o errexit -c 'rm -rf ../escape'",
        )
        green_commands = (
            "command -v rm",
            "command -V rm",
            "env -u FOO sh -o errexit -c 'rm -rf build'",
            "env -C .. true && rm -rf build",
        )
        for expected, commands in (("red", red_commands), ("green", green_commands)):
            for command in commands:
                with self.subTest(command=command):
                    request = operation(APPROVAL, {"command": command}, self.target)
                    self.assertEqual(policy.classify(request), expected)

    def test_sol_second_compaction_interrupts_and_resume_raises_budget(self):
        first = self.worker("compact 1")
        self.assertEqual(first.returncode, 0, first.stderr)
        sid = self.session()
        second = self.worker("compact 1", sid)
        self.assertEqual(second.returncode, 79, second.stderr)
        escalation = json.loads((self.target / ".task-tmp" / "compaction-escalation.json").read_text())
        self.assertEqual((escalation["compaction_count"], escalation["allowed_compactions"]), (2, 1))
        self.assertEqual(escalation["session_id"], sid)
        resumed = self.worker("hello", sid)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        state = json.loads((self.config / "pool-sessions" / f"{sid}.json").read_text())
        self.assertEqual(state["allowed_compactions"], 2)
        self.assertEqual(state["compaction_count"], 2)
        still_sol = self.worker("compact 1", sid)
        self.assertEqual(still_sol.returncode, 79, still_sol.stderr)
        self.assertEqual(len(self.rpc("turn/interrupt")), 2)

    def test_restart_and_idle_exit_release_the_socket(self):
        self.assertEqual(self.worker("hello").returncode, 0)
        first = json.loads(self.pool_command("status").stdout)
        original_socket = Path(json.loads((self.config / "pool_state.json").read_text())["socket_path"])
        self.env["BBX_POOL_IDLE_SEC"] = "0.6"
        restarted = self.pool_command("restart")
        self.assertEqual(restarted.returncode, 0, restarted.stderr)
        self.assertNotEqual(first["pid"], json.loads(restarted.stdout)["pid"])
        self.assertFalse(original_socket.exists())
        deadline = time.monotonic() + 4
        while (self.config / "pool_state.json").exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertFalse(json.loads(self.pool_command("status").stdout)["running"])

    def test_worker_lock_and_dispatch_summary(self):
        running = subprocess.Popen(
            ["sh", str(self.bridge), "run-worker", "sol", str(self.target), self.task("paired held")],
            env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 3
            log = self.root / "rpc.jsonl"
            while time.monotonic() < deadline and not (log.exists() and "paired held" in log.read_text()):
                time.sleep(.02)
            self.assertEqual(self.worker("must be locked").returncode, 74)
            other = self.bridge_command("run-reviewer", self.reader_target, self.task("paired release"))
            self.assertEqual(other.returncode, 0, other.stderr)
            self.assertEqual(running.communicate(timeout=5)[0], "final paired held")
            self.assertEqual(running.returncode, 0)
        finally:
            if running.poll() is None:
                running.kill()
                running.communicate()

        dispatch_path = self.root / "dispatch.json"
        dispatch_path.write_text(json.dumps(legacy_dispatch()))
        receipt = {**legacy_receipt(), "state": "input-required", "head_sha": BASE_SHA, "commits": [],
                   "reason_code": "BLOCKED_ON_DEPENDENCY"}
        (self.root / "receipt-fixture.json").write_text(json.dumps(receipt))
        result = self.bridge_command("run-worker", "astra", self.target, dispatch_path)
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        self.assertEqual(set(summary), {"status", "head_sha", "session_id", "git_stat", "evidence", "assumptions", "board"})
        self.assertEqual(summary["status"], "input-required")
        self.assertEqual(summary["git_stat"], "0 files changed")
        self.assertEqual(summary["board"].splitlines()[2], "⚠️ 中文暗礁: 无；BLOCKED_ON_DEPENDENCY")
        self.assertEqual(json.loads((self.target / ".task-tmp" / "receipt.json").read_text()), receipt)

    def test_silent_exec_fallback_has_same_feature_and_effort_settings(self):
        (self.root / "rpc-disabled").touch()
        output = self.root / "last-message.txt"
        result = self.bridge_command("run-plan-audit", "--effort", "medium", self.reader_target, self.task("plan"), output)
        self.assertEqual((result.returncode, result.stdout), (0, "fallback-final"), result.stderr)
        self.assertEqual(output.read_text(), "fallback-final")
        self.assertNotIn("intermediate", result.stderr)
        argv = json.loads((self.root / "exec_args.json").read_text())
        self.assertIn('service_tier="fast"', argv)
        self.assertIn('model_reasoning_effort="medium"', argv)
        self.assertFalse(any(arg.startswith("shell_environment_policy.set.TMPDIR=") for arg in argv))
        self.assertFalse((self.reader_target / ".task-tmp").exists())
        self.assertIn("view_image", argv)
        self.assertIn("image_generation", argv)
        self.assertTrue(any(arg.startswith("model_catalog_json=") for arg in argv))
        self.assertGreater(self.stats()["suppressed_output_bytes"], 500)

    def test_review_delta_native_exec_and_resume_help(self):
        from bbx_pool_bridge import exec_arguments

        codex = shutil.which("codex")
        if not codex:
            self.skipTest("Codex CLI is unavailable")
        env = dict(self.env, CODEX_HOME=str(self.source))
        version = subprocess.run([codex, "--version"], cwd=self.root, env=env,
                                 capture_output=True, text=True, check=True)
        if version.stdout.strip() != "codex-cli 0.170.0":
            self.skipTest("This parser contract targets Codex CLI 0.170.0")

        for role in ("sol", "reviewer"):
            for sid in ("", "04b1b4bd-6f40-47e5-a1f7-462a0f2678dc"):
                with self.subTest(role=role, resume=bool(sid)):
                    args = exec_arguments(codex, self.source, str(self.target), role, None, sid,
                                          self.root / "final", None)
                    help_text = subprocess.run([*args, "--help"], cwd=self.root, env=env,
                                               capture_output=True, text=True, timeout=10)
                    self.assertEqual(help_text.returncode, 0, help_text.stderr)
                    usage = "Usage: codex exec resume [OPTIONS]" if sid else "Usage: codex exec [OPTIONS]"
                    self.assertIn(usage, help_text.stdout)

    def test_outbound_projection_drops_paths_and_raw_values(self):
        secret = str(self.root / "secret")
        projected = to_outbound_allowlist_record({
            "event_id": secret, "ts_minute": secret, "repo_hash": secret, "component": {},
            "local_only": {"codex_rollout": secret}, "exit_code": secret, "action": "pool_probe",
            "metrics": {"effort": secret, "requested_tier": ["unexpected"], "output_tokens": secret,
                        "raw_diag": secret, "pool_hit": True, "spawn_ms": 3.1},
        })
        self.assertNotIn(secret, json.dumps(projected))
        self.assertEqual(projected["metrics"], {"pool_hit": True, "spawn_ms": 3.1})

    def test_publisher_rules_permissions_and_daemon_rotation(self):
        self.assertEqual(self.worker("hello").returncode, 0)
        checkout = self.root / "publisher"
        release = checkout / "plugin"
        for sub in ("rules", "runtime", "scripts"):
            (release / sub).mkdir(parents=True, exist_ok=True)
        (checkout / "scripts").mkdir()
        shutil.copyfile(ROOT / "scripts" / "publish-plugin-release.sh", checkout / "scripts" / "publish-plugin-release.sh")
        for name in ("GEMINI.md", "WORKFLOWS.md", "extra.md"):
            (release / "rules" / name).touch()
        for name in ("plugin.json", "hooks.json"):
            (release / name).write_text("{}")
        for path in RUNTIME.glob("bbx_pool*.py"):
            shutil.copyfile(path, release / "runtime" / path.name)
        shutil.copyfile(self.pool_script, release / "runtime" / "bbx_codex_pool.py")
        shutil.copyfile(PLUGIN / "scripts" / "bbx_schema.py", release / "scripts" / "bbx_schema.py")
        (release / "scripts" / "codex_net_gateway.py").write_text("def clean_gateway_proxy_env(*args): return {}\n")
        (release / "scripts" / "triage_mailer.py").write_text(
            "from bbx_schema import get_config_dir\ndef ensure_triage_env_template(path): return path\n")
        ctl = self.root / "launchctl"
        ctl.write_text("#!/bin/sh\nexit 1\n")
        ctl.chmod(0o700)
        env = dict(self.env, PATH=f"{self.root}{os.pathsep}{self.env['PATH']}")

        def git(*args):
            return subprocess.run(["git", "-C", str(checkout), *args], env=env, capture_output=True, check=True)

        def commit():
            git("add", "plugin")
            git("-c", "user.name=Release Test", "-c", "user.email=release@example.test", "commit", "-m", "fixture")

        git("init", "-b", "main")
        commit()
        link = self.root / "active-plugin"
        publish = ["sh", str(checkout / "scripts" / "publish-plugin-release.sh"),
                   "--plugin-link", str(link), "--releases-root", str(self.root / "releases"),
                   "--plist-dir", str(self.root / "plists")]
        rejected = subprocess.run(publish, env=env, text=True, capture_output=True)
        self.assertEqual(rejected.returncode, 72, rejected.stderr)
        self.assertFalse(link.exists())
        (release / "rules" / "extra.md").unlink()
        commit()
        success = subprocess.run(publish, env=env, text=True, capture_output=True)
        self.assertEqual(success.returncode, 0, success.stderr)
        installed = link / "runtime" / "bbx_codex_pool.py"
        self.assertTrue(os.access(installed, os.X_OK))
        # The snapshot is intentionally read-only. Restore fixture permissions for cleanup.
        self.addCleanup(self.writable_release, link.resolve())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and (self.config / "pool_state.json").exists():
            time.sleep(.02)
        self.assertFalse(json.loads(self.pool_command("status").stdout)["running"])

    @staticmethod
    def writable_release(root):
        for directory, directories, files in os.walk(root):
            Path(directory).chmod(0o700)
            for name in files:
                (Path(directory) / name).chmod(0o600)


class TestSocketProbe(unittest.TestCase):
    def test_probe_uses_short_tmp_path_and_cleans_up_on_socket_errors(self):
        pool = TestPoolAndProbes()
        pool.root = Path("/tmp") / ("long" * 40)
        for error in (None, PermissionError("bind denied"), OSError("bind failed")):
            with (
                self.subTest(error=error),
                patch.object(tempfile, "TemporaryDirectory") as directory,
                patch.object(socket, "socket") as create_socket,
            ):
                temp = directory.return_value
                temp.__enter__.return_value = "/tmp/bbx-probe-fixture"
                bind = create_socket.return_value.__enter__.return_value.bind
                bind.side_effect = error
                self.assertIs(pool.check_socket_bind(), error is None)
                self.assertEqual(directory.call_args.kwargs["dir"], "/tmp")
                create_socket.assert_called_once_with(socket.AF_UNIX, socket.SOCK_STREAM)
                self.assertEqual(Path(bind.call_args.args[0]).parent, Path("/tmp/bbx-probe-fixture"))
                temp.__exit__.assert_called_once()


class TestTelemetryClassification(unittest.TestCase):
    def test_bridge_outcomes_match_hook_events(self):
        bridge = 'TAG="audit run" env TAG2=verify sh "/opt/BBX Plugin/codex-bridge.sh"'
        cases = (
            ("run-worker sol", "sol_worker_run", 70, "exit status 70", "GATE_NONZERO_EXIT"),
            ("resume-worker sol", "sol_worker_run", 78, "exit code 78", "GATE_NONZERO_EXIT"),
            ("run-worker sol", "sol_worker_run", 1, "exit 1", "GATE_NONZERO_EXIT"),
            ("run-worker sol", "sol_worker_run", 75, "exit status 75", "CODEX_UPSTREAM_TIMEOUT"),
            ("run-worker sol", "sol_worker_run", 1, "CODEX_UPSTREAM_TIMEOUT", "CODEX_UPSTREAM_TIMEOUT"),
            ("resume-worker sol", "sol_worker_run", 79, "exit 79", "SOL_COMPACTION_ESCALATION"),
            ("run-worker astra", "astra_worker_run", 0, "exit 79 CODEX_UPSTREAM_TIMEOUT", "NONE"),
            ("resume-worker sol", "sol_worker_run", 0, "", "NONE"),
            ("resume-reviewer", "reviewer_run", 0, "", "NONE"),
            ("run-plan-audit", "plan_audit_run", 0, "", "NONE"),
            ("probe", "pool_probe", 0, "", "NONE"),
            ("probe", "pool_probe", 78, "last result was exit 0", "GATE_NONZERO_EXIT"),
        )
        with patch("bbx_pool_bridge.append_event") as append:
            for subcommand, action, rc, error, kind in cases:
                with self.subTest(subcommand=subcommand, rc=rc, error=error):
                    args = {"CommandLine": f"{bridge} {subcommand} task"}
                    event = classify_post_tool("run_command", args, error, reported_exit=rc)
                    expected = ("codex_bridge", action, rc, rc != 0, kind)
                    self.assertEqual(event, expected)
                    if error and rc and subcommand != "probe":
                        self.assertEqual(classify_post_tool("run_command", args, error), expected)
                    record(action, rc, 0, err_str=error)
                    row = append.call_args.kwargs
                    self.assertEqual(
                        tuple(row[key] for key in ("component", "action", "exit_code", "is_anomaly", "anomaly_type")),
                        expected,
                    )

    def test_shell_target_and_immediate_subcommand_control_classification(self):
        cases = (
            ("grep recast worktree.sh", "other", "run_command"),
            ('python3 -c "print(\'worktree.sh recast\')"', "other", "run_command"),
            ('sh -c "worktree.sh recast"', "other", "run_command"),
            ("echo recast && worktree.sh recast", "other", "run_command"),
            ("worktree.sh recast | cat", "other", "run_command"),
            ("worktree.sh recast\nprintf done", "other", "run_command"),
            ("bash worktree.sh recast", "worktree", "recast_worktree"),
            ("zsh worktree.sh land-agile", "worktree", "agile_land"),
            ("env -u FOO sh /path/codex-bridge.sh run-worker sol", "codex_bridge", "sol_worker_run"),
            ("env --unset=FOO sh /path/codex-bridge.sh run-worker sol", "codex_bridge", "sol_worker_run"),
            ('worktree.sh create "recast later"', "worktree", "run_command"),
            ('codex-bridge.sh run-worker other "run-worker sol"', "codex_bridge", "run_command"),
            ("verify-module.sh orders", "verify_module", "run_command"),
            ("assemble-candidate.sh orders", "assemble_candidate", "run_command"),
            ("prepare-candidate.sh orders", "prepare_candidate", "run_command"),
            ("promote-candidate.sh orders", "promote_candidate", "run_command"),
        )
        for cmd, component, action in cases:
            with self.subTest(command=cmd):
                result = classify_post_tool("run_command", {"CommandLine": cmd}, "exit code 1", reported_exit=0)
                self.assertEqual(result, (component, action, 0, False, "NONE"))
        notes = classify_post_tool("write_to_file", {"TargetFile": "task/recast-notes.md"}, "")
        self.assertEqual(notes, ("worktree", "recast_notes_written", 0, False, "NONE"))

    def test_error_text_with_exit_zero_requires_explicit_success(self):
        args = {"CommandLine": "sh codex-bridge.sh run-worker sol"}
        for error in ("expected exit 0, got crash", "expected exit code 0, got crash"):
            with self.subTest(error=error):
                self.assertEqual(
                    classify_post_tool("run_command", args, error),
                    ("codex_bridge", "sol_worker_run", 1, True, "GATE_NONZERO_EXIT"),
                )
                self.assertEqual(
                    classify_post_tool("run_command", args, error, reported_exit=0),
                    ("codex_bridge", "sol_worker_run", 0, False, "NONE"),
                )
        self.assertEqual(classify_bridge_outcome(1, None), (True, "GATE_NONZERO_EXIT"))

    def test_only_known_other_tool_errors_are_suppressed(self):
        for error in ("File does not exist", "target content not found", "StartLine is greater than EndLine",
                      "Agent is mid-turn"):
            with self.subTest(error=error):
                self.assertEqual(classify_post_tool("read_file", {}, error), ("other", "read_tool", 1, False, "NONE"))
        self.assertEqual(
            classify_post_tool("read_file", {}, "exit code 2: connection reset"),
            ("other", "read_tool", 2, True, "TOOL_EXEC_ERROR"),
        )
        self.assertEqual(
            classify_post_tool("run_command", {"CommandLine": "verify-module.sh orders"}, "file does not exist"),
            ("verify_module", "run_command", 1, True, "GATE_NONZERO_EXIT"),
        )
