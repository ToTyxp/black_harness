"""Contract tests for the shared offline endpoints and byte-transparent capture."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from scripts.bbx_capture import CaptureWriter, LAYERS, SCHEMA_VERSION, redact_env, redact_secrets, snapshot_codex_home
from scripts.bbx_capture.capture_schema import REDACTED, _open_parent
from scripts.bbx_capture.fake_codex import FakeServer
from scripts.bbx_capture.fake_upstream import OriginHandler, SocksHandler, write_ports
from scripts.bbx_capture.rpc_capture import RpcCapture
from scripts.bbx_capture.runtime_contract import git_fence
from bbx_exec_supervisor import fallback
from guards.defaults import DEFAULT_MAX_CONSEC_NET_ERRS

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "scripts" / "capture-codex-wrapper"
FAKE = WRAPPER.parent / "bbx_capture" / "fake_codex.py"
FRAME_KEYS = {
    "schema", "seq", "ts", "layer", "event", "run_id", "dispatch_id", "session_id",
    "rpc_id", "thread_id", "turn_id", "payload", "redacted",
}


def frames(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def init_step_repo(worker):
    scratch = worker / ".task-tmp"
    scratch.mkdir(parents=True)
    repo = scratch / "step-repo.git"
    subprocess.run(["git", "init", "--bare", repo], check=True, capture_output=True)

    def git(*argv):
        return subprocess.check_output(["git", f"--git-dir={repo}", f"--work-tree={worker}", *argv],
                                       cwd=worker, text=True, stderr=subprocess.DEVNULL).strip()

    git("config", "user.name", "Capture Fixture")
    git("config", "user.email", "capture-fixture@example.invalid")
    git("commit", "--allow-empty", "-m", "base")
    hooks = ROOT / "plugin" / "runtime" / "hooks"
    git("config", "core.hooksPath", str(hooks))
    return git


def receive(stream, size):
    data = bytearray()
    deadline = time.monotonic() + 8
    while len(data) < size:
        if not select.select([stream], [], [], max(0, deadline - time.monotonic()))[0]:
            raise TimeoutError(f"Received only {len(data)} of {size} bytes")
        chunk = os.read(stream.fileno(), size - len(data))
        if not chunk:
            break
        data.extend(chunk)
    return bytes(data)


class CaptureFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.log = self.root / "capture" / "wire.jsonl"
        self.home = self.root / "codex-home"
        self.home.mkdir()
        self.env = {key: value for key, value in os.environ.items()
                    if key not in {"BBX_CAPTURE_TARGET_CODEX", "BBX_FAKE_SCENARIO", "FAKE_ROOT"}}
        self.env.update(BBX_CAPTURE_LOG=str(self.log), CODEX_HOME=str(self.home),
                        BBX_CAPTURE_RUN_ID="run", BBX_CAPTURE_DISPATCH_ID="dispatch", BBX_CAPTURE_SESSION_ID="")

    def invoke(self, *args, data=b"", executable=WRAPPER):
        return subprocess.run([executable, *map(str, args)], cwd=self.root, env=self.env,
                              input=data, capture_output=True, timeout=10)

    @contextmanager
    def start(self, *args):
        with subprocess.Popen([WRAPPER, *args], cwd=self.root, env=self.env, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0) as process:
            try:
                yield process
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)

    def assert_ok(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)


class TestCaptureSchema(CaptureFixture):
    def test_redaction_retains_prompt_protocol_and_line_structure(self):
        source = {
            "prompt": "普通 prompt\nMODE=dev\nexport TRIAGE_API_KEY=env-fixture\nBearer bearer-fixture sk-ab_123",
            "auth": {"access_token": "access-fixture", "refresh_token": "refresh-fixture",
                     "id_token": "id-fixture", "tokens": {"nested": "token-fixture"}, "api_key": "api-fixture"},
            "protocol": {"threadId": "t", "tokenUsage": {"outputTokens": 128}},
            "stream": 'plain\n{"api_key":"embedded-fixture"}\nunchanged\n',
        }
        cleaned, hidden = redact_secrets(source)
        self.assertTrue(hidden)
        self.assertEqual(cleaned["prompt"],
                         f"普通 prompt\nMODE=dev\nexport TRIAGE_API_KEY={REDACTED}\nBearer {REDACTED} {REDACTED}")
        self.assertEqual(cleaned["protocol"], source["protocol"])
        self.assertEqual(set(cleaned["auth"].values()), {REDACTED})
        self.assertEqual(cleaned["stream"].splitlines()[2:], ["unchanged"])
        self.assertEqual(json.loads(cleaned["stream"].splitlines()[1])["api_key"], REDACTED)
        names = ["OPENAI_API_KEY", "TRIAGE_API_KEY", "SMTP_PASS", "ORG_TOKEN", "DB_SECRET", "SSH_KEY", "DB_PASSWORD"]
        clean_env, hidden = redact_env({**dict.fromkeys(names, "secret"), "MODE": "dev"})
        self.assertTrue(hidden)
        self.assertEqual(clean_env, {**dict.fromkeys(names, REDACTED), "MODE": "dev"})
        self.assertEqual(redact_secrets(source["protocol"]), (source["protocol"], False))

    def test_writer_redacts_credentials_in_fields_keys_and_embedded_text(self):
        metadata = {"auth_json_content": False, "auth_json_raw": {}, "has_auth_json": True}
        written = CaptureWriter(self.log).write("codex_rpc", "request", {
            **metadata,
            "headers": {"AUTHORIZATION": "Basic dGVzdDpmaXh0dXJl", "Content-Type": "text/plain"},
            "Auth_JSON": {"credential": "auth-object-fixture"},
            "Authorization: Basic dGVzdDprZXk=": "header name in evidence",
            "diagnostic": (
                'Authorization: basic dGVzdDp0ZXh0\r\n'
                'login password="quoted \\"password fixture" accepted\n'
                '-----BEGIN RSA PRIVATE KEY-----\nprivate-key-fixture\n-----END RSA PRIVATE KEY-----\n'
            ),
            "stream": 'before\n{"auth_raw":"raw-fixture","apiKey":"embedded-key-fixture"}\nafter\n',
        })
        self.assertTrue(written["redacted"])
        captured = frames(self.log)[0]["payload"]
        before, embedded, after = captured["stream"].splitlines()
        self.assertEqual((before, after), ("before", "after"))
        self.assertEqual(json.loads(embedded), {"auth_raw": REDACTED, "apiKey": REDACTED})
        self.assertEqual({key: value for key, value in captured.items() if key != "stream"}, {
            **metadata,
            "headers": {"AUTHORIZATION": f"Basic {REDACTED}", "Content-Type": "text/plain"},
            "Auth_JSON": REDACTED,
            f"Authorization: Basic {REDACTED}": "header name in evidence",
            "diagnostic": f"Authorization: basic {REDACTED}\r\nlogin password={REDACTED} accepted\n{REDACTED}\n",
        })
        self.assertEqual(redact_secrets(captured)[0], captured)

    def test_file_permissions_symlinks_and_shared_parent(self):
        self.log.parent.mkdir(mode=0o755)
        self.log.touch(mode=0o644)
        writer = CaptureWriter(self.log)
        frame = writer.write("codex_rpc", "request", {"SK_TOKEN": "fixture"}, rpc_id=0)
        self.assertEqual(set(frame), FRAME_KEYS)
        self.assertEqual((frame["schema"], frame["seq"], frame["rpc_id"]), (SCHEMA_VERSION, 1, 0))
        self.assertTrue(frame["redacted"])
        self.assertEqual(stat.S_IMODE(self.log.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.log.parent.stat().st_mode), 0o700)
        self.assertEqual(LAYERS, {"host_hook", "worktree_promote", "codex_rpc", "gateway_net",
                                  "git_hook", "transcript", "rehearsal"})
        with self.assertRaises(ValueError):
            writer.write("invalid", "request", {})
        link = self.log.with_name("link.jsonl")
        link.symlink_to(self.log)
        aliased_dir = self.root / "alias"
        aliased_dir.symlink_to(self.log.parent, target_is_directory=True)
        for path in (link, aliased_dir / self.log.name):
            with self.assertRaises(OSError):
                CaptureWriter(path).write("codex_rpc", "request", {})
        self.assertEqual(len(frames(self.log)), 1)
        shared = Path("/tmp")
        with patch("scripts.bbx_capture.capture_schema.os.fchmod") as chmod:
            os.close(_open_parent(shared))
        chmod.assert_not_called()

    def test_concurrent_append_resumes_sequence_without_sidecar(self):
        CaptureWriter(self.log).write("rehearsal", "seed", "!" * 30000)
        script = (
            "import sys; from scripts.bbx_capture import CaptureWriter; "
            "writer = CaptureWriter(sys.argv[1]); "
            "[writer.write('rehearsal', 'row', {'worker': sys.argv[2], 'n': n}) for n in range(15)]"
        )
        processes = [subprocess.Popen([sys.executable, "-B", "-c", script, self.log, str(index)],
                                      cwd=ROOT) for index in range(4)]
        try:
            for process in processes:
                self.assertEqual(process.wait(timeout=10), 0)
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                    process.wait()
        values = frames(self.log)
        self.assertEqual([frame["seq"] for frame in values], list(range(1, 62)))
        self.assertEqual({(f["payload"]["worker"], f["payload"]["n"]) for f in values[1:]},
                         {(str(worker), n) for worker in range(4) for n in range(15)})
        self.assertEqual(list(self.log.parent.iterdir()), [self.log])

    def test_snapshot_auth_metadata_and_catalog_summary(self):
        auth = self.home / "auth.json"
        auth.write_text('{"access_token":"AUTH_NEVER_READ"}', encoding="utf-8")
        try:
            auth.stat()
        except PermissionError:
            self.skipTest("Seatbelt sandbox forbids auth.json metadata reads")
        self.assertFalse(snapshot_codex_home(self.home)["prepared"])
        config = self.home / "config.toml"
        config.write_bytes(b"network = true\r\n")
        (self.home / "skills").mkdir()
        (self.home / "memories").mkdir()
        (self.home / ".env").write_text("MODE=dev\nOPENAI_API_KEY=fixture\nOTHER=sk-envfixture\n")
        models = [{"input_modalities": ["text"], "include_apps_usage_instructions": True}]
        (self.home / "catalog_sanitized.json").write_text(json.dumps({"models": models}))
        opening = os.open

        def guarded(path, *args, **kwargs):
            self.assertNotEqual(Path(path).name, "auth.json")
            return opening(path, *args, **kwargs)

        with patch("scripts.bbx_capture.capture_schema.os.open", side_effect=guarded):
            snapshot = snapshot_codex_home(self.home)
            self.assertEqual(snapshot, {
                "prepared": True, "config_toml": "network = true\r\n",
                "catalog_sanitized": {"model_count": 1, "all_text_only": True, "skills_usage_disabled": True,
                                      "plugin_usage_disabled": True, "apps_usage_disabled": False},
                "env": {"MODE": "dev", "OPENAI_API_KEY": REDACTED, "OTHER": REDACTED},
                "has_skills_dir": True, "has_memories_dir": True, "has_auth_json": True,
            })
            config.unlink()
            os.link(auth, config)
            self.assertIsNone(snapshot_codex_home(self.home)["config_toml"])
        self.assert_ok(self.invoke("--version"))
        snapshot, probe = frames(self.log)
        self.assertEqual((snapshot["event"], probe["event"]), ("codex_home_snapshot", "cli_probe"))
        self.assertTrue(snapshot["redacted"])
        self.assertNotIn("AUTH_NEVER_READ", self.log.read_text())


class TestCodexTap(CaptureFixture):
    def test_rpc_stderr_redacts_streamed_private_keys_before_writing(self):
        start = b"diagnostic \xfe\r\n-----BEGIN OPENSSH PRIVATE KEY-----\r\npem-first-fixture\r\n"
        rest = (b"pem-second-fixture\n-----END OPENSSH PRIVATE KEY----- done\n"
                b"-----BEGIN PRIVATE KEY-----\ntruncated-pem-fixture")
        split = start.index(b"PRIVATE KEY")
        target = self.root / "target"
        target.write_text(f"#!{sys.executable}\n"
                          "import os, sys\n"
                          f"os.write(2, {start[:split]!r})\n"
                          f"os.write(2, {start[split:]!r})\n"
                          "sys.stdin.buffer.read(1)\n"
                          f"os.write(2, {rest!r})\n")
        target.chmod(0o700)
        self.env["BBX_CAPTURE_TARGET_CODEX"] = str(target)

        def stderr_frames():
            return [(f["payload"]["text"], f["redacted"]) for f in frames(self.log) if f["event"] == "rpc_stderr"]

        with self.start("app-server", "--stdio") as process:
            self.assertEqual(receive(process.stderr, len(start)), start)
            first = [("diagnostic \udcfe\r", False), (REDACTED, True), (REDACTED, True)]
            self.assertEqual(stderr_frames(), first)
            self.assertEqual(process.communicate(b"\n", timeout=8), (b"", rest))
            self.assertEqual(process.returncode, 0)

        self.assertEqual(stderr_frames(), first + [
            (REDACTED, True), (f"{REDACTED} done", True), (REDACTED, True), (REDACTED, True),
        ])

    def test_rpc_stderr_relay_survives_deep_json_redaction(self):
        stderr = b"[" * 750 + b'{"auth_json":"deep-credential-fixture"}' + b"]" * 750 + b"\nnext diagnostic\n"
        target = self.root / "target"
        target.write_text(f"#!{sys.executable}\nimport os\nos.write(2, {stderr!r})\n")
        target.chmod(0o700)
        self.env["BBX_CAPTURE_TARGET_CODEX"] = str(target)

        result = self.invoke("app-server", "--stdio")
        self.assert_ok(result)
        self.assertEqual(result.stderr, stderr)
        self.assertEqual(frames(self.log)[-1]["payload"]["text"], "next diagnostic")
        self.assertNotIn(b"deep-credential-fixture", self.log.read_bytes())

    def test_probe_debug_fallback_resume_and_no_capture(self):
        for argv in (("--version",), ("--help",), ("--no-daemon", "-a", "never", "exec", "--help"),
                     ("--no-daemon", "-a", "never", "exec", "resume", "--help")):
            self.assertIn(b"codex-cli", self.invoke(*argv).stdout)
        models = self.invoke("--no-daemon", "debug", "models", "-c", "exec")
        self.assertTrue(json.loads(models.stdout)["models"])
        output = self.root / "result.md"
        resume_id = "12345678-1234-1234-1234-123456789abc"
        for command in (("exec",), ("exec", "resume", resume_id)):
            result = self.invoke(*command, "-o", output, "-", data=b"ordinary\xff prompt\n")
            self.assert_ok(result)
            self.assertIn(b"single-shot intermediate", result.stdout)
            self.assertEqual(result.stderr, b"single-shot stderr\n")
        captured = frames(self.log)
        self.assertEqual([f["event"] for f in captured],
                         ["cli_probe"] * 4 + ["debug_models", "fallback_exec", "fallback_exec"])
        for fallback in captured[-2:]:
            self.assertEqual(fallback["payload"]["stdin"].encode("utf-8", "surrogateescape"), b"ordinary\xff prompt\n")
            self.assertEqual(fallback["payload"]["output"], "fallback-final")
            self.assertEqual(fallback["thread_id"], fallback["session_id"])
            self.assertEqual(fallback["dispatch_id"], "dispatch")
        self.assertEqual((captured[-1]["thread_id"], captured[-1]["session_id"]), (resume_id, resume_id))
        before = self.log.read_bytes()
        del self.env["BBX_CAPTURE_LOG"]
        self.assert_ok(self.invoke("--version"))
        self.assertEqual(self.log.read_bytes(), before)

    def test_live_fallback_is_incremental_and_preserves_bytes_and_exit(self):
        target = self.root / "target"
        target.write_text(f"#!{sys.executable}\n"
                          "import os, pathlib, sys\n"
                          "os.write(1, b'start\\xff')\n"
                          "os.write(2, b'diagnostic\\xfe')\n"
                          "data = sys.stdin.buffer.read()\n"
                          "os.write(1, data)\n"
                          "os.write(2, b'x' * len(data))\n"
                          "pathlib.Path(sys.argv[-1]).write_bytes(b'final\\xff')\n"
                          "sys.exit(23)\n")
        target.chmod(0o700)
        self.env["BBX_CAPTURE_TARGET_CODEX"] = str(target)
        with self.start("exec", "-o", "out") as process:
            self.assertEqual(receive(process.stdout, 6), b"start\xff")
            self.assertEqual(receive(process.stderr, 11), b"diagnostic\xfe")
            data = b"full prompt\xff\r\n" + b"content\n" * 20000 + b"SMTP_PASS=message-secret\r\n"
            stdout, stderr = process.communicate(data, timeout=8)
            self.assertEqual(stdout, data)
            self.assertEqual(stderr, b"x" * len(data))
            self.assertEqual(process.wait(timeout=5), 23)
        [capture] = frames(self.log)
        self.assertEqual(capture["payload"]["exit_code"], 23)
        self.assertEqual(capture["payload"]["output"].encode("utf-8", "surrogateescape"), b"final\xff")
        self.assertTrue(capture["redacted"])
        self.assertNotIn("message-secret", self.log.read_text())

    def test_fallback_does_not_capture_previous_output_after_disconnect(self):
        self.env["BBX_FAKE_SCENARIO"] = json.dumps({"counter_file": "counter", "turns": [
            {"final": "first answer"},
            {"events": [{"type": "disconnect"}]},
        ]})
        output = self.root / "result.txt"
        self.assert_ok(self.invoke("exec", "-o", output, "-", data=b"first prompt"))
        failed = self.invoke("exec", "-o", output, "-", data=b"second prompt")
        self.assertEqual(failed.returncode, 75, failed.stderr)
        self.assertEqual(output.read_text(), "first answer")
        first, second = (frame["payload"] for frame in frames(self.log))
        self.assertEqual((first["exit_code"], first["output"]), (0, "first answer"))
        self.assertEqual((second["exit_code"], second["output"]), (75, None))

    def test_rpc_interleaves_turns_and_approval_responses(self):
        with self.start("--no-daemon", "app-server", "--stdio") as process:
            def send(message):
                process.stdin.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")

            def receive_rpc():
                self.assertTrue(select.select([process.stdout], [], [], 8)[0])
                return json.loads(process.stdout.readline())

            send({"id": 0, "method": "initialize", "params": {"clientInfo": {"name": "tap"}}})
            self.assertEqual(receive_rpc()["id"], 0)
            pairs = []
            for request in (1, 2):
                send({"id": request, "method": "thread/start", "params": {"cwd": str(self.root)}})
                thread = receive_rpc()["result"]["thread"]["id"]
                send({"id": request + 2, "method": "turn/start",
                      "params": {"threadId": thread, "input": [{"text": "approval pwd"}]}})
                turn = receive_rpc()["result"]["turn"]["id"]
                approval = receive_rpc()["id"]
                pairs.append((request, thread, turn, approval))
            for _, thread, turn, approval in reversed(pairs):
                send({"id": approval, "result": {"decision": "accept"}})
                notifications = [receive_rpc() for _ in range(3)]
                self.assertTrue(all((n["params"]["threadId"], n["params"]["turnId"]) == (thread, turn)
                                    for n in notifications))
            process.stdin.close()
            self.assertEqual(process.wait(timeout=5), 0)

        captured = frames(self.log)
        first = captured[0]
        self.assertEqual((first["event"], first["payload"]["method"], first["rpc_id"]), ("rpc_in", "initialize", 0))
        for request, thread, turn, approval in pairs:
            start_out = next(f for f in captured if f["event"] == "rpc_out" and f["rpc_id"] == request + 2)
            self.assertEqual((start_out["thread_id"], start_out["turn_id"]), (thread, turn))
            both = [f for f in captured if f["rpc_id"] == approval]
            self.assertEqual([f["event"] for f in both], ["rpc_out", "rpc_in"])
            self.assertTrue(all((f["thread_id"], f["turn_id"], f["payload"]["method"])
                                == (thread, turn, "item/commandExecution/requestApproval") for f in both))

    def test_rpc_id_namespaces_and_nested_context(self):
        recorded = []
        rpc = RpcCapture(lambda event, payload, **ids: recorded.append((event, payload, ids)))
        for direction, message in (
            ("in", {"id": 7, "method": "turn/start", "params": {"threadId": "thread-A"}}),
            ("out", {"id": 7, "method": "item/fileChange/requestApproval",
                     "params": {"thread": {"id": "thread-B"}, "turn": {"id": "turn-B"}}}),
            ("in", {"id": 7, "result": {"decision": "decline"}}),
            ("out", {"id": 7, "result": {"turn": {"id": "turn-A"}}}),
            ("out", {"method": "item/started", "params": {"turnId": "turn-A", "item": {"id": "item-A"}}}),
            ("out", {"method": "item/completed", "params": {"itemId": "item-A"}}),
        ):
            rpc.line(direction, json.dumps(message).encode())
        self.assertEqual([(ids["thread_id"], ids["turn_id"]) for _, _, ids in recorded],
                         [("thread-A", None), ("thread-B", "turn-B"), ("thread-B", "turn-B"),
                          ("thread-A", "turn-A"), ("thread-A", "turn-A"), ("thread-A", "turn-A")])


class TestFakeScenario(CaptureFixture):
    def test_resume_preserves_the_requested_session_in_capture(self):
        resume_id = "12345678-1234-1234-1234-123456789abc"
        self.env["BBX_FAKE_SCENARIO"] = json.dumps({"events": []})
        result = self.invoke("exec", "resume", resume_id, "-o", self.root / "result", "-", data=b"fixture")
        self.assert_ok(result)
        capture = frames(self.log)[-1]
        self.assertEqual((capture["event"], capture["thread_id"], capture["session_id"]),
                         ("fallback_exec", resume_id, resume_id))

    def test_single_shot_explicit_network_retries_override_watchdog_default(self):
        self.env["CODEX_MAX_CONSEC_NET_ERRS"] = "4"
        self.env["BBX_FAKE_SCENARIO"] = json.dumps({"events": [{"type": "network_error", "retries": 2}]})
        run = self.invoke("exec", "-", data=b"fixture", executable=FAKE)
        self.assertEqual(run.returncode, 75, run.stderr)
        self.assertEqual(run.stderr.count(b"Reconnecting"), 2)

    def test_single_shot_compaction_budget_by_role(self):
        self.env.update(CODEX_BLACKBOX_CONFIG_DIR=str(self.root / "cfg"), CODEX_MAX_WALL_SEC="8",
                        BBX_FAKE_SCENARIO=json.dumps({"events": [{"type": "compact", "count": 1}] * 2}))
        (self.home / ".env").touch(mode=0o600)
        prompt = self.root / "prompt.txt"
        prompt.write_text("fixture")
        for role, expected in (("sol", (79, "compaction_escalation")), ("astra", (0, ""))):
            with self.subTest(role=role):
                args = SimpleNamespace(role=role, effort=None, cwd=str(self.root), session=None, schema=None,
                                       codex=str(WRAPPER), prompt=prompt, output=self.root / f"{role}.txt",
                                       sid_out=self.root / f"{role}.session")
                with patch.dict(os.environ, self.env, clear=True):
                    status, _, metrics = fallback(args, self.home)
                self.assertEqual((status, metrics.get("anomaly_reason")), expected, metrics)
                self.assertEqual(metrics["compaction_count"], 2)
                if role == "astra":
                    self.assertEqual(args.output.read_text(), "final fixture")

    def test_server_releases_finished_turns_and_unsubscribed_threads(self):
        server = FakeServer(None, None)
        send = self.enterContext(patch("scripts.bbx_capture.fake_codex.send"))

        def request(method, **params):
            send.reset_mock()
            server.dispatch({"id": 1, "method": method, "params": params})
            return send.call_args_list[0].kwargs["result"]

        threads = [request("thread/start")["thread"]["id"] for _ in range(3)]
        self.assertEqual(set(server.threads), set(threads))
        for idx, sid in enumerate(threads):
            tid = request("turn/start", threadId=sid, input=[{"text": "fixture"}])["turn"]["id"]
            self.assertEqual(server.turns, {})
            self.assertEqual(request("turn/interrupt", threadId=sid, turnId=tid), {})
            send.assert_called_once_with(id=1, result={})
            self.assertEqual(request("thread/unsubscribe", threadId=sid), {"status": "unsubscribed"})
            self.assertEqual(set(server.threads), set(threads[idx + 1:]))

        sid = threads[0]
        self.assertEqual(request("thread/resume", threadId=sid)["thread"]["id"], sid)
        request("turn/start", threadId=sid, input=[{"text": "approval pwd"}])
        [approval_id] = server.waiting
        self.assertEqual(len(server.turns), 1)
        server.dispatch({"id": approval_id, "result": {"decision": "accept"}})
        self.assertEqual((server.turns, server.waiting), ({}, {}))
        request("thread/unsubscribe", threadId=sid)
        self.assertEqual(server.threads, {})

    def test_step_receipt_disconnect_and_counter_in_real_worker_cwd(self):
        worker = self.root / "worker"
        scratch = worker / ".task-tmp"
        git = init_step_repo(worker)
        base = git("rev-parse", "HEAD")
        helper = scratch / "bbx-step-git"
        git("config", "bbx.moduleId", "demo")
        git("config", "bbx.mode", "agile")
        git("config", "bbx.runId", "demo-run")
        git("config", "bbx.sliceId", "demo")
        helper.write_bytes((ROOT / "plugin/runtime/bbx-step-git.sh").read_bytes())
        helper.chmod(0o700)
        self.env.update(HOME=str(self.home), CODEX_BLACKBOX_CONFIG_DIR=str(self.root / "cfg"),
                        CODEX_BLACKBOX_LOG_DIR=str(self.root / "logs"))
        scope = {"allowed": ["app/**"], "protected": ["app/protected/**"]}
        (scratch / "scope.json").write_text(json.dumps(scope))

        overrides = {"state": "blocked", "summary": "缺少演练输入", "assumptions": ["输入由上游提供"]}
        scenario = self.root / "scenario.json"
        scenario.write_text(json.dumps({"counter_file": "counter", "turns": [
            {"events": [{"type": "commit", "files": {"app/split.txt": "split"}, "role": "refactor-split"}]},
            {"events": [{"type": "commit", "files": {"app/progress.txt": "saved"}}, {"type": "disconnect"}]},
            {"events": []},
            {"events": [{"type": "commit", "files": {"app/protected/x.txt": "deny"}}]},
            overrides,
        ]}))
        self.env["BBX_FAKE_SCENARIO"] = str(scenario)
        output = self.root / "receipt.json"
        task = {"run_id": "demo-run", "slice_id": "demo", "round_id": "r1", "spec_version": 1,
                "base_sha": base, "expected_head_sha": base, "scope": scope,
                "intent": "Fixture exercise", "verify_cmd": "true"}

        def run(round_id, expected_head):
            git("config", "bbx.roundId", round_id)
            task.update(round_id=round_id, expected_head_sha=expected_head)
            prompt = "An unrelated object {}\n" + json.dumps(task)
            return self.invoke("exec", "--cd", worker, "-o", output, "-", data=prompt.encode(), executable=FAKE)

        def assert_trailers(round_id, head):
            git_fence.verify_round_trailers(str(scratch / "step-repo.git"), [head],
                                            run_id="demo-run", slice_id="demo", round_id=round_id)

        self.assert_ok(run("r1", base))
        head = git("rev-parse", "HEAD")
        self.assertEqual(set(json.loads(output.read_text())), {"state", "summary", "assumptions"})
        self.assertEqual(json.loads(output.read_text())["state"], "completed")
        self.assertIn("BBX-Role: refactor-split", git("show", "-s", "--format=%B", head))
        assert_trailers("r1", head)
        self.assertEqual(run("r2", head).returncode, 75)
        salvaged = git("rev-parse", "HEAD")
        self.assertNotEqual(salvaged, head)
        self.assertEqual(git("show", f"{salvaged}:app/progress.txt"), "saved")
        assert_trailers("r2", salvaged)
        self.assert_ok(run("r3", salvaged))
        self.assertNotEqual(run("r4", salvaged).returncode, 0)
        self.assertFalse((worker / "app" / "protected").exists())
        self.assertEqual(git("rev-parse", "HEAD"), salvaged)
        self.assert_ok(run("r5", salvaged))
        self.assertEqual(json.loads(output.read_text()), overrides)
        self.assertEqual((self.root / "counter").read_text(), "5\n")


_POOL_TURNS = """\
import asyncio
import json
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from bbx_codex_pool import Broker

async def main(requests):
    broker = Broker(Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4]))
    await broker.rpc.start(broker.executable, broker.home)
    try:
        return [await broker.run_turn(request, asyncio.StreamReader()) for request in requests]
    finally:
        await broker.rpc.close()

print(json.dumps(asyncio.run(main(json.load(sys.stdin)))))
"""


class TestScenarioPool(CaptureFixture):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.target = self.root / "worker"
        self.target.mkdir()
        self.reader_target = self.root / "review"
        self.reader_target.mkdir()
        self.env.update(HOME=str(self.home), CODEX_BLACKBOX_CONFIG_DIR=str(self.root / "cfg"),
                        CODEX_BLACKBOX_LOG_DIR=str(self.root / "logs"), TMPDIR=str(self.root),
                        BBX_CAPTURE_TARGET_CODEX=str(FAKE), PYTHONDONTWRITEBYTECODE="1",
                        CODEX_IDLE_TIMEOUT_SEC="3")
        (self.home / ".env").touch(mode=0o600)
        (self.home / "config.toml").touch(mode=0o600)
        (self.home / "catalog_sanitized.json").write_text(json.dumps({"models": []}))

    def turns(self, *requests):
        messages = [{"cwd": str(self.target if role in {"sol", "astra"} else self.reader_target), "repo": str(self.repo),
                     "role": role, "prompt": prompt, "output_schema": schema}
                    for role, prompt, schema in requests]
        command = [sys.executable, "-B", "-c", _POOL_TURNS, ROOT / "plugin/runtime",
                   self.env["CODEX_BLACKBOX_CONFIG_DIR"], WRAPPER, self.home]
        Path(self.env["CODEX_BLACKBOX_CONFIG_DIR"]).mkdir()
        result = subprocess.run(command, env=self.env, cwd=self.root, text=True, capture_output=True,
                                input=json.dumps(messages), timeout=35)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def rpc(self, method):
        return [frame["payload"]["message"] for frame in frames(self.log)
                if frame["event"] == "rpc_in" and frame["payload"]["method"] == method]

    def test_compaction_budget_by_role(self):
        self.env["BBX_FAKE_SCENARIO"] = json.dumps({"events": [{"type": "compact", "count": 1}] * 2})
        sol, astra = self.turns(("sol", "fixture", None), ("astra", "fixture", None))
        self.assertEqual((sol["status"], sol["anomaly_reason"]), (79, "compaction_escalation"))
        self.assertEqual((astra["status"], astra["anomaly_reason"], astra["final"]), (0, "", "final fixture"))
        self.assertEqual([result["metrics"]["compaction_count"] for result in (sol, astra)], [2, 2])
        self.assertEqual([msg["params"]["threadId"] for msg in self.rpc("turn/interrupt")], [sol["session_id"]])

    def test_default_network_errors_trigger_pool_watchdog(self):
        self.env.pop("CODEX_MAX_CONSEC_NET_ERRS", None)
        self.env.pop("CODEX_MAX_NET_ERRS", None)
        self.env["BBX_FAKE_SCENARIO"] = json.dumps({"events": [{"type": "network_error"}]})
        [result] = self.turns(("sol", "reconnect", None))
        self.assertEqual((result["status"], result["anomaly_reason"]), (75, "upstream_network_errors"))
        errors = [f for f in frames(self.log) if f["event"] == "rpc_out" and f["payload"]["method"] == "error"]
        self.assertEqual(len(errors), DEFAULT_MAX_CONSEC_NET_ERRS)

    def test_structured_compaction_waits_for_pool_interrupt(self):
        base = "a" * 40
        task = {"run_id": "compaction", "slice_id": "docs", "round_id": "r1", "spec_version": 1,
                "base_sha": base, "expected_head_sha": base, "intent": "Test compaction",
                "scope": {"allowed": ["docs/**"], "protected": []}, "verify_cmd": "true"}
        self.env["BBX_FAKE_SCENARIO"] = json.dumps({"turns": [
            {"final": "ready"},
            {"events": [{"type": "compact", "count": 2, "wait_interrupt": True}]},
            {"final": "still ready"},
        ]})
        warm, result, followup = self.turns(
            ("sol", "Warm up app-server", None),
            ("sol", json.dumps(task), {"type": "object"}),
            ("sol", "Use the same app-server again", None),
        )
        self.assertEqual(warm["final"], "ready")
        self.assertEqual((result["status"], result["anomaly_reason"]), (79, "compaction_escalation"))
        self.assertEqual([msg["params"]["threadId"] for msg in self.rpc("turn/interrupt")], [result["session_id"]])
        completions = [f["payload"]["message"]["params"]["turn"]["status"] for f in frames(self.log)
                       if f["thread_id"] == result["session_id"] and f["event"] == "rpc_out"
                       and f["payload"]["method"] == "turn/completed"]
        self.assertEqual(completions, ["interrupted"])
        self.assertEqual(followup["final"], "still ready")
        self.assertEqual(len(self.rpc("initialize")), 1)

    def test_approvals_review_audit_and_watchdog_exit_codes(self):
        self.env["BBX_FAKE_SCENARIO"] = json.dumps({"turns": [
            {"events": [
                {"type": "approval", "command": "pwd"},
                {"type": "approval", "command": "git push origin main"},
                {"type": "approval", "kind": "fileChange"},
                {"type": "approval", "kind": "permissions", "params": {"permissions": {}}},
            ]},
            {"events": [], "final": {"status": "reviewed", "findings": []}},
            {"events": [], "final": "AUDIT_OK"},
            {"events": [{"type": "approval", "kind": "fileChange",
                         "params": {"grantRoot": str(self.reader_target)}}]},
            {"events": [{"type": "compact", "count": 1}] * 2},
            {"events": [{"type": "network_error"}]},
        ]})
        self.env["CODEX_MAX_CONSEC_NET_ERRS"] = "2"
        decisions, review, audit, blocked, compaction, reconnect = self.turns(
            ("sol", "exercise approvals", None),
            ("reviewer", "Inspect fixture", None),
            ("plan-audit", "Inspect plan", None),
            ("reviewer", "Inspect fixture", None),
            ("sol", "compaction", None),
            ("sol", "reconnect", None),
        )
        self.assertEqual(decisions["status"], 0, decisions)
        accepted, denied, file_change, permissions = json.loads(decisions["final"])
        self.assertEqual((accepted, denied), ("accepted", "denied"))
        self.assertIn("decision", file_change)
        self.assertEqual(permissions, {"permissions": {}})
        self.assertEqual((review["status"], json.loads(review["final"])["status"]), (0, "reviewed"))
        self.assertEqual((audit["status"], audit["final"]), (0, "AUDIT_OK"))
        self.assertEqual(blocked["status"], 0)
        self.assertEqual(json.loads(blocked["final"]), [{"decision": "decline"}])
        self.assertEqual(list(self.reader_target.iterdir()), [])
        self.assertEqual((compaction["status"], reconnect["status"]), (79, 75))
        self.assertEqual(reconnect["anomaly_reason"], "upstream_network_errors")
        errors = [f for f in frames(self.log) if f["event"] == "rpc_out" and f["payload"]["method"] == "error"]
        self.assertEqual(len(errors), 2)


class TestGatewayCapture(CaptureFixture):
    def record(self, event, **payload):
        CaptureWriter(self.log).write("gateway_net", event, payload)

    def test_origin_upgrade_and_legacy_statuses_over_stream(self):
        state = {"loc": "SG", "colo": "SIN", "ws_mode": "101"}
        server = SimpleNamespace(port_to_proxy={42: "fixture"}, map_lock=threading.Lock(),
                                 load_state=lambda: {"fixture": state}, record=self.record)
        path = "/backend-api/codex/responses"

        def request(extra, route=path):
            server_socket, client = socket.socketpair()

            def serve():
                with server_socket:
                    OriginHandler(server_socket, ("127.0.0.1", 42), server)

            with server_socket, client:
                peer = threading.Thread(target=serve, daemon=True)
                peer.start()
                client.settimeout(5)
                client.sendall(f"GET {route} HTTP/1.1\r\nHost: example.invalid\r\n{extra}\r\n".encode())
                response = bytearray()
                while len(response) < 4096 and (data := client.recv(4096)):
                    response.extend(data)
                peer.join(timeout=5)
                self.assertFalse(peer.is_alive(), "origin did not close the stream")
                return response

        upgrade = "Upgrade: websocket\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
        response = request(upgrade + "Connection: keep-alive\r\n")
        self.assertIn(b"101 Switching Protocols\r\n", response)
        self.assertIn(b"Connection: Upgrade\r\n", response)
        self.assertIn(b"Upgrade: websocket\r\n", response)
        self.assertIn(b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n", response)
        self.assertIn(b"400 Bad Request", request("Upgrade: websocket\r\n"))
        del state["ws_mode"]
        self.assertIn(b"401 Unauthorized", request(upgrade))
        state["ws_broken"] = True
        self.assertIn(b"502 Bad Gateway", request(upgrade))
        self.assertIn(b"loc=SG", request("", "/cdn-cgi/trace"))
        del state["loc"]
        self.assertIn(b"502 Bad Gateway", request(upgrade))
        captures = frames(self.log)
        self.assertTrue(all(f["layer"] == "gateway_net" and f["event"] == "origin_request" for f in captures))
        self.assertEqual(captures[0]["payload"],
                         {"path": path, "upstream": "fixture", "loc": "SG", "status_code": 101, "ws_handshake_101": True})
        self.assertEqual([f["payload"]["status_code"] for f in captures], [101, 400, 401, 502, 200, 502])

    def test_socks_domain_port_drops_and_atomic_publish(self):
        state = {"fixture": {"drop_dial": False}}
        server = SimpleNamespace(upstream="fixture", load_state=lambda: state, record=self.record)
        handler = object.__new__(SocksHandler)
        handler.server = server
        handler.request, client = socket.socketpair()
        with handler.request, client:
            # Stop after logging the requested destination; the test uses a local stream.
            with patch("scripts.bbx_capture.fake_upstream.socket.create_connection", side_effect=OSError("test stop")):
                server.origin_port = 111
                client.sendall(b"\x05\x01\x00\x05\x01\x00\x03\x0fexample.invalid\x01\xbb")
                with self.assertRaisesRegex(OSError, "test stop"):
                    handler.handle()
            self.assertEqual(client.recv(2), b"\x05\x00")
            state["fixture"]["drop_dial"] = True
            handler.handle()
        self.assertEqual([f["payload"] for f in frames(self.log)], [
            {"domain": "example.invalid", "port": 443, "upstream": "fixture", "drop_dial": False},
            {"domain": None, "port": None, "upstream": "fixture", "drop_dial": True},
        ])
        output = self.root / "ports.json"
        write_ports(output, 111, [])
        write_ports(output, 222, [{"name": "fixture"}])
        self.assertEqual(json.loads(output.read_text()), {"origin_port": 222, "upstreams": [{"name": "fixture"}]})


if __name__ == "__main__":
    unittest.main()
