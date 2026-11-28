"""Exercise the patrol role, pinned snapshots, and offline probe boundaries."""

import asyncio
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugin"
sys.path[:0] = [str(PLUGIN), str(PLUGIN / "scripts"), str(PLUGIN / "runtime")]

import bbx_adapters as adapters
import bbx_exec_supervisor as supervisor
import bbx_git
from bbx_hook_events import classify_bridge_outcome
from bbx_pool_home import write_json
from bbx_pool_rpc import AppServer
from bbx_pool_turn import PROFILE_PATROL, PROFILE_PATROL_READONLY, Turn, instructions, role_settings
from guards import defaults, policy
from guards.pool_approval import PERMISSIONS, ApprovalPolicy, operation
from scripts.bbx_capture import auditor_rpc
from telemetry_store import VALID_ACTIONS, to_outbound_allowlist_record

SESSION = "12345678-1234-1234-1234-123456789abc"
COMMAND_APPROVAL = "item/commandExecution/requestApproval"
SANDBOX = "/usr/bin/sandbox-exec"


class PatrolFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="bbx-patrol-test-"))).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.config = self.root / "config"
        self.config.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "CODEX_BLACKBOX_CONFIG_DIR": str(self.config),
            "GH_TOKEN": "synthetic-gh", "GITHUB_TOKEN": "synthetic-github", "GH_CONFIG_DIR": "",
            "XDG_CONFIG_HOME": "", "PATH": os.pathsep.join((str(self.bin), os.defpath)),
        }))
        self.git("init", "-q", "-b", "main", "--template=")
        self.git("config", "user.name", "Patrol Test")
        self.git("config", "user.email", "patrol@example.invalid")
        self.source = self.repo / "source.txt"
        self.source.write_text("pinned\n")
        self.git("add", self.source.name)
        self.git("commit", "-qm", "initial")
        self.oid = self.git("rev-parse", "HEAD")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True).strip()

    def gh_fixture(self):
        secret = self.home / ".config/gh/hosts.yml"
        secret.parent.mkdir(parents=True)
        secret.write_text("synthetic credentials")
        executable = self.bin / "gh"
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o700)
        return secret, executable


class PatrolRoleTests(PatrolFixture):
    def test_defaults_and_overrides(self):
        self.assertEqual(defaults.ROLE_DEFAULTS["patrol"], (defaults.DEFAULT_SOL_MODEL, "medium", "fast"))
        self.assertEqual(defaults.PATROL_TIMER_LAUNCHD_PREFIX, "com.gemini-codex.patrol")
        self.assertEqual((defaults.DEFAULT_PATROL_COOLDOWN_SEC, defaults.DEFAULT_PATROL_MAX_ISSUES_PER_RUN,
                          defaults.DEFAULT_PATROL_MAX_OPEN_DRAFTS, defaults.DEFAULT_PATROL_MAX_PROBES_PER_RUN,
                          defaults.DEFAULT_PATROL_REPRO_TIMEOUT_SEC), (86400, 5, 15, 8, 60))
        with patch.dict(os.environ, CODEX_SOL_MODEL="sol-env", CODEX_ASTRA_MODEL="astra-env"):
            self.assertEqual(role_settings("patrol", None), ("sol-env", "medium", "fast", False))
            self.assertEqual(role_settings("patrol", "high", "astra", True), ("astra-env", "high", "fast", True))
            self.assertEqual(role_settings("patrol", "low", "custom-sol"), ("custom-sol", "low", "ultrafast", False))

    def test_approval_guard_preserves_worker_and_reviewer_policy(self):
        secret, gh = self.gh_fixture()
        patrol = ApprovalPolicy(self.config, self.repo, None, False, role="patrol")
        worker = ApprovalPolicy(self.config, self.repo, None, False)
        self.assertEqual(policy.CREDENTIAL_ROOTS, ("~/.ssh", "~/.aws"))
        for method, args in (
            (COMMAND_APPROVAL, {"command": "gh status"}),
            (COMMAND_APPROVAL, {"command": f"{gh} status"}),
            (COMMAND_APPROVAL, {"command": "cat ~/.config/gh/hosts.yml"}),
            ("item/fileChange/requestApproval", {"fileChanges": {str(secret): {}}}),
            (PERMISSIONS, {"permissions": {}}),
            ("item/requestPermissions", {"permissions": {}}),
            (PERMISSIONS, {"permissions": {"network": {"enabled": True}}}),
            (COMMAND_APPROVAL, {"command": "pwd", "additionalPermissions": {"network": {"enabled": True}}}),
        ):
            with self.subTest(method=method, args=args):
                op = operation(method, args, str(self.repo))
                self.assertEqual(patrol.classify(op), "red")
                self.assertEqual(worker.classify(op), "green")
        self.assertEqual(patrol.classify(operation(COMMAND_APPROVAL, {"command": "pwd"}, str(self.repo))), "green")

    def test_pool_sends_offline_profiles_and_declines_unexpected_approvals(self):
        secret, gh = self.gh_fixture()

        async def run(readonly):
            app = AppServer()
            app.send = Mock()
            request = {"repo": str(self.repo), "role": "patrol", "prompt": "review", "readonly": readonly,
                       "effort": "high", "model": "custom-sol", "output_schema": {"type": "object"}}
            with self.assertRaisesRegex(ValueError, "managed review checkout"):
                Turn(app, self.config, {**request, "cwd": str(self.repo), "readonly": False})
            with bbx_git.patrol_oid_sandbox(self.repo, self.oid, config_dir=self.config) as work:
                turn = Turn(app, self.config, {**request, "cwd": str(work)})

                async def call(method, params, **_):
                    if method == "thread/start":
                        return {"thread": {"id": SESSION, "cwd": str(work)}}
                    if method == "turn/start":
                        turn.queue.put_nowait({"id": 1, "method": PERMISSIONS,
                                               "params": {"permissions": {"network": {"enabled": True}}}})
                        turn.queue.put_nowait({"id": 2, "method": COMMAND_APPROVAL, "params": {"command": "pwd"}})
                        turn.queue.put_nowait({"method": "turn/completed", "params": {"turn": {
                            "id": "turn", "status": "completed",
                            "items": [{"type": "agentMessage", "id": "message", "text": "{}"}],
                        }}})
                        return {"turn": {"id": "turn"}}
                    return {}

                app.call = AsyncMock(side_effect=call)
                result = await turn.run()
                self.assertEqual((result["status"], result["final"]), (0, "{}"), result)
                profile = PROFILE_PATROL_READONLY if readonly else PROFILE_PATROL
                start, start_turn = [entry.args[1] for entry in app.call.call_args_list[:2]]
                self.assertEqual((start["permissions"], start["approvalPolicy"]), (profile, "never"))
                self.assertEqual(start["developerInstructions"], instructions(readonly, "patrol"))
                self.assertEqual((start["model"], start_turn["effort"], start_turn["outputSchema"]),
                                 ("custom-sol", "high", request["output_schema"]))
                config = start["config"]
                self.assertEqual(config["project_doc_max_bytes"], 0)
                self.assertFalse(config["features"]["multi_agent"])
                self.assertEqual(config["shell_environment_policy"]["exclude"], ["GH_TOKEN", "GITHUB_TOKEN"])
                perms = config["permissions"][profile]
                self.assertEqual(perms["network"], {"enabled": False})
                self.assertEqual(perms["filesystem"].get(str(work)), None if readonly else "write")
                for path in (secret.parent, gh, self.repo):
                    self.assertEqual(perms["filesystem"][str(path)], "none")
                self.assertEqual([entry.args[0]["result"] for entry in app.send.call_args_list],
                                 [{"permissions": {}}, {"decision": "decline"}])

        for readonly in (False, True):
            with self.subTest(readonly=readonly):
                asyncio.run(run(readonly))
                # The test fixture uses a fixed upstream session ID for fresh turns.
                (self.config / "pool-sessions" / f"{SESSION}.json").unlink()

    def test_exec_uses_same_profile_and_strips_tokens_before_both_launches(self):
        secret, gh = self.gh_fixture()
        with self.assertRaisesRegex(ValueError, "managed review checkout"):
            supervisor.exec_arguments("codex", self.home, str(self.repo), "patrol", None, "", "out", None)
        with bbx_git.patrol_oid_sandbox(self.repo, self.oid, config_dir=self.config) as work:
            for readonly, profile in ((False, PROFILE_PATROL), (True, PROFILE_PATROL_READONLY)):
                argv = supervisor.exec_arguments("codex", self.home, str(work), "patrol", "high", "", "out", "schema",
                                                 model="custom-sol", repo=self.repo, readonly=readonly)
                self.assertEqual(argv[argv.index("-a") + 1], "never")
                self.assertEqual(argv[argv.index("-m") + 1], "custom-sol")
                self.assertIn('model_reasoning_effort="high"', argv)
                self.assertIn(f'default_permissions="{profile}"', argv)
                self.assertIn("project_doc_max_bytes=0", argv)
                settings = tomllib.loads("\n".join(arg for arg in argv if arg.startswith((
                    f"permissions.{profile}.", "shell_environment_policy.",
                ))))
                self.assertEqual(settings["shell_environment_policy"]["exclude"], ["GH_TOKEN", "GITHUB_TOKEN"])
                self.assertFalse(settings["permissions"][profile]["network"]["enabled"])
                filesystem = settings["permissions"][profile]["filesystem"]
                self.assertEqual(filesystem.get(str(work)), None if readonly else "write")
                self.assertEqual([filesystem[str(path)] for path in (self.repo, secret.parent, gh)], ["none"] * 3)

            (self.home / ".env").touch()
            args = SimpleNamespace(codex="codex", cwd=str(work), repo=str(self.repo), role="patrol", effort=None,
                                   session="", schema=None, prompt=self.root / "prompt", output=self.root / "output",
                                   sid_out=self.root / "session")
            args.prompt.write_text("inspect")
            program = "import os; assert 'GH_TOKEN' not in os.environ and 'GITHUB_TOKEN' not in os.environ"
            with (patch.object(supervisor, "exec_arguments", return_value=[sys.executable, "-B", "-c", program]),
                  patch.object(supervisor.subprocess, "run", wraps=subprocess.run) as launch):
                self.assertEqual(supervisor.fallback(args, self.home)[0], 0)
            self.assertTrue(set(policy.PATROL_STRIP_ENV_VARS).isdisjoint(launch.call_args.kwargs["env"]))
            self.assertEqual(os.environ["GH_TOKEN"], "synthetic-gh")


class PatrolCheckoutTests(PatrolFixture):
    def test_pinned_checkout_excludes_dirty_state_and_rebuilds_same_session(self):
        self.source.write_text("new HEAD\n")
        self.git("commit", "-qam", "advance")
        tip = self.git("rev-parse", "HEAD")
        self.source.write_text("dirty\n")
        (self.repo / ".venv").symlink_to(self.home, target_is_directory=True)
        with patch.dict(os.environ, GIT_DIR=str(self.root / "wrong_git_dir")):
            with bbx_git.patrol_oid_sandbox(self.repo, self.oid, config_dir=self.config) as work:
                self.assertTrue(policy.review_sandbox_cwd(work))
                self.assertEqual((work / self.source.name).read_text(), "pinned\n")
                self.assertEqual({path.name for path in work.iterdir()}, {self.source.name})
                (work / self.source.name).write_text("changed in exploration")
        self.assertFalse(work.parent.exists())
        sessions = self.config / "pool-sessions"
        sessions.mkdir()
        write_json(sessions / f"{SESSION}.json", {"cwd": str(work)})
        with bbx_git.patrol_oid_sandbox(self.repo, self.oid, config_dir=self.config, session_id=SESSION) as resumed:
            self.assertEqual(resumed, work)
            self.assertEqual((resumed / self.source.name).read_text(), "pinned\n")
        with self.assertRaisesRegex(ValueError, "different checkout"):
            with bbx_git.patrol_oid_sandbox(self.repo, tip, config_dir=self.config, session_id=SESSION):
                self.fail("The session must stay bound to the original commit")
        with bbx_git.patrol_oid_sandbox(self.repo, None, config_dir=self.config) as head:
            self.assertEqual((head / self.source.name).read_text(), "new HEAD\n")
        self.assertEqual(self.source.read_text(), "dirty\n")

    def test_empty_repo_and_external_tracked_symlinks_fail_explicitly(self):
        empty = self.root / "empty"
        subprocess.run(["git", "init", "-q", str(empty)], check=True)
        for oid, error in ((None, "with a commit at HEAD"), (self.oid, "Pinned patrol commit is unavailable")):
            with self.subTest(oid=oid), self.assertRaisesRegex(ValueError, error):
                with bbx_git.patrol_oid_sandbox(empty, oid, config_dir=self.config):
                    self.fail("The repository has no commit")
        link = self.repo / ".venv"
        link.symlink_to(self.home, target_is_directory=True)
        self.git("add", "-f", link.name)
        self.git("commit", "-qm", "external link")
        with self.assertRaisesRegex(bbx_git.schema.SchemaError, "symlink leaves the tree"):
            with bbx_git.patrol_oid_sandbox(self.repo, self.git("rev-parse", "HEAD"), config_dir=self.config):
                self.fail("A tracked escaping symlink must fail materialization")

    def test_adapter_pins_explorer_and_skeptic_and_passes_schema(self):
        self.source.write_text("uncommitted")
        schema = {"type": "object"}
        paths = []

        def pool(_config, _codex, _home, request):
            work = Path(request["cwd"])
            self.assertTrue(policy.review_sandbox_cwd(work))
            self.assertEqual((work / self.source.name).read_text(), "pinned\n")
            self.assertIs(request["output_schema"], schema)
            self.assertEqual(request["role"], "patrol")
            paths.append(work)
            if not request["readonly"]:
                (work / self.source.name).write_text("exploration edit")
            return {"status": 0, "final": "{}"}

        with (patch.object(adapters, "_codex_executable", return_value="codex"),
              patch.object(adapters, "_proxy_preflight", return_value={}),
              patch.object(adapters, "prepare_home", return_value=self.home),
              patch.object(adapters.bbx_codex_pool, "run_request", side_effect=pool) as dispatch,
              patch.object(adapters, "record") as record):
            for readonly in (False, True):
                result = adapters.run_review(backend="codex", repo_dir=str(self.repo), prompt_text="inspect",
                                             role="patrol", readonly=readonly, output_schema=schema,
                                             checkout_oid=self.oid)
                self.assertTrue(result.ok, result)
                self.assertEqual(record.call_args.args[0], "patrol_run")
                self.assertEqual(dispatch.call_args.args[-1]["readonly"], readonly)
            failed = adapters.run_review(backend="codex", repo_dir=str(self.repo), prompt_text="inspect",
                                         role="patrol", checkout_oid="0" * 40)
            self.assertEqual((failed.exit_code, failed.reason), (75, "patrol_sandbox_failed"))
            self.assertEqual(record.call_args.kwargs["err_str"], "patrol_sandbox_failed")
            self.assertEqual(dispatch.call_count, 2)
        self.assertTrue(all(not path.exists() for path in paths))
        self.assertNotEqual(*paths)


class PatrolProbeTests(PatrolFixture):
    def replace_seatbelt_with_shell(self):
        original_popen = subprocess.Popen

        def launch(args, *rest, **kwargs):
            if args[0] == SANDBOX:
                self.assertIn("(deny network*)", args[2])
                self.assertIn("(deny file-write*)", args[2])
                self.assertIn(f'(deny file-read* (subpath "{self.home / ".config/gh"}"))', args[2])
                self.assertIn("(deny process-exec", args[2])
                self.assertTrue(kwargs["start_new_session"])
                self.assertTrue(set(policy.PATROL_STRIP_ENV_VARS).isdisjoint(kwargs["env"]))
                args = args[3:]
            return original_popen(args, *rest, **kwargs)

        return patch.object(bbx_git.subprocess, "Popen", side_effect=launch)

    @unittest.skipUnless(sys.platform == "darwin", "The probe requires a Seatbelt executable")
    def test_process_group_reaped_after_normal_exit_and_timeout(self):
        self.source.write_text("dirty")
        child = """
import pathlib, signal, sys, time
if sys.argv[2] == 'True':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
pathlib.Path(sys.argv[1]).touch()
time.sleep(30)
"""
        script = """
import json, os, pathlib, subprocess, sys, time
tmp = pathlib.Path(os.environ['TMPDIR'])
assert pathlib.Path(__file__) == tmp / 'repro_probe'
assert pathlib.Path('source.txt').read_text() == 'pinned\\n'
ready = tmp / 'ready'
child = subprocess.Popen([sys.executable, '-B', '-c', sys.argv[1], str(ready), sys.argv[2]])
while not ready.exists():
    time.sleep(0.01)
print(f'child={child.pid}', flush=True)
if sys.argv[2] == 'True':
    time.sleep(30)
pathlib.Path(os.environ['PATROL_RESULT_PATH']).write_text(json.dumps({'observed': 'pinned'}))
"""
        command = shlex.quote(sys.executable) + ' -B "$PATROL_REPRO_SCRIPT" ' + shlex.quote(child)
        with self.replace_seatbelt_with_shell():
            for timed_out in (False, True):
                with self.subTest(timed_out=timed_out):
                    result = bbx_git.run_patrol_probe_cmd(
                        self.repo, pinned_oid=self.oid, probe_cmd=f"{command} {timed_out}",
                        probe_script=script, timeout_sec=1 if timed_out else 5,
                    )
                    self.assertEqual((result["ok"], result["timed_out"], result["exit_code"]),
                                     (not timed_out, timed_out, 124 if timed_out else 0), result)
                    self.assertEqual(result["reason"], "PATROL_PROBE_TIMEOUT" if timed_out else "")
                    self.assertEqual(result["result"], None if timed_out else {"observed": "pinned"})
                    pid = int(re.search(r"child=(\d+)", result["output_tail"])[1])
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)

    @unittest.skipUnless(sys.platform == "darwin", "The probe requires a Seatbelt executable")
    def test_result_symlink_is_never_read_by_host(self):
        secret, _ = self.gh_fixture()
        command = f'ln -s {shlex.quote(str(secret))} "$PATROL_RESULT_PATH"'
        with self.replace_seatbelt_with_shell():
            result = bbx_git.run_patrol_probe_cmd(self.repo, pinned_oid=self.oid, probe_cmd=command)
        self.assertEqual(result["reason"], "PATROL_RESULT_INVALID", result)
        self.assertIsNone(result["result"])
        self.assertNotIn("synthetic credentials", json.dumps(result))

    @unittest.skipUnless(sys.platform == "darwin", "macOS Seatbelt is required")
    def test_kernel_denies_credentials_network_and_checkout_writes(self):
        started = subprocess.run([SANDBOX, "-p", "(version 1) (allow default)", "/usr/bin/true"],
                                 capture_output=True, text=True)
        if started.returncode == 71 and "sandbox_apply: Operation not permitted" in started.stderr:
            self.skipTest("The runner cannot apply a nested Seatbelt profile")
        self.assertEqual(started.returncode, 0, started.stderr)
        secret, gh = self.gh_fixture()
        script = """
import errno, os, pathlib, socket, subprocess, sys

def denied(operation):
    try:
        operation()
    except OSError as error:
        assert error.errno in (errno.EPERM, errno.EACCES), error
    else:
        raise AssertionError('operation was allowed')

assert 'GH_TOKEN' not in os.environ and 'GITHUB_TOKEN' not in os.environ
denied(pathlib.Path(sys.argv[1]).read_bytes)
denied(lambda: subprocess.run([sys.argv[2]], check=True))
source = pathlib.Path('source.txt')
assert source.read_text() == 'pinned\\n'
denied(lambda: source.write_text('changed'))
with socket.socket() as sock:
    denied(lambda: sock.bind(('127.0.0.1', 0)))
pathlib.Path(os.environ['PATROL_RESULT_PATH']).write_text('{"checked":true}')
"""
        command = f'{shlex.quote(sys.executable)} -B "$PATROL_REPRO_SCRIPT" {shlex.join([str(secret), str(gh)])}'
        result = bbx_git.run_patrol_probe_cmd(self.repo, pinned_oid=self.oid, probe_cmd=command, probe_script=script)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["result"], {"checked": True})


class PatrolObservabilityTests(unittest.TestCase):
    def test_silent_preflight_checks_only_loopback_and_never_records(self):
        with (patch.object(adapters, "record") as record, patch.object(adapters, "probe_status") as pool,
              patch.object(adapters.socket, "create_connection") as connect,
              patch.dict(os.environ, BBX_PROXY_HOST="127.0.0.1", BBX_PROXY_PORT="12345", BBX_PROXY_TCP_TIMEOUT_MS="100")):
            self.assertEqual(adapters.check_proxy_health_silent(), {"ok": True, "bind_host": "127.0.0.1", "proxy_port": 12345})
            connect.assert_called_once_with(("127.0.0.1", 12345), timeout=0.1)
            connect.side_effect = ConnectionRefusedError("offline")
            result = adapters.check_proxy_health_silent()
            self.assertEqual((result["ok"], result["reason"]), (False, "proxy_port_unreachable"))
            record.assert_not_called()
            pool.assert_not_called()

    def test_patrol_telemetry_preserves_action_and_classifies_structured_failures(self):
        self.assertIn("patrol_run", VALID_ACTIONS)
        self.assertEqual(to_outbound_allowlist_record({"action": "patrol_run"})["action"], "patrol_run")
        for reason in ("review_sandbox_failed", "patrol_sandbox_failed", "codex_home_preflight_failed", "pool_draining"):
            self.assertEqual(classify_bridge_outcome(75, json.dumps({"reason": reason})), (True, "GATE_NONZERO_EXIT"))
            self.assertEqual(classify_bridge_outcome(75, "CODEX_UPSTREAM_TIMEOUT", reason=reason),
                             (True, "GATE_NONZERO_EXIT"))
        self.assertEqual(classify_bridge_outcome(75, "upstream_network_errors"), (True, "CODEX_UPSTREAM_TIMEOUT"))

    def test_patrol_prompt_hash_audits_both_roles(self):
        for profile, readonly in ((PROFILE_PATROL, False), (PROFILE_PATROL_READONLY, True)):
            for valid in (False, True):
                with self.subTest(profile=profile, valid=valid):
                    text = instructions(readonly, "patrol") if valid else instructions(not readonly, "patrol")
                    msg = SimpleNamespace(method="thread/start", frame=object(),
                                          params={"permissions": profile, "developerInstructions": text})
                    check = Mock()
                    with patch.object(auditor_rpc, "_thread_setup", return_value=[msg]):
                        auditor_rpc.developer_prompt(SimpleNamespace(manifest={}), check)
                    self.assertEqual(check.fail.called, not valid)
                    check.need.assert_not_called()
