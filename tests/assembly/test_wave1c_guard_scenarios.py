"""Exercise guard policies through Codex, the warm pool, installed hooks and releases."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from threading import Event
import tomllib
import unittest
from unittest.mock import patch

from assembly.build_release import validate_release_snapshot
from assembly.codex_project import project_hooks
from assembly.container import build_runtime
from boxes.codex_runner.app_server import AppServer
from boxes.codex_runner.turn import _check_security, _thread_params
from contracts.ports.guard_contract import (
    RPC_COMMAND_APPROVAL, RPC_FILE_CHANGE_APPROVAL, RPC_PERMISSIONS_APPROVAL,
    RpcApprovalRequest, TurnSandboxRequest,
)
from scripts.checks.check_guard_ssot import scan_repository
from tests.assembly._assembly_test_base import AssemblyTestBase, REPO_ROOT, RuntimeTestBase
from tests._support.fake_codex_server import thread_settings
from tests.assembly.fixtures import git, ledger_rows
from tests.contracts import _codex_runner_test_base as peers


def permission(path, access="write"):
    entry = {"path": {"type": "path", "path": str(path)}, "access": access}
    return {"fileSystem": {"entries": [entry]}}


class GuardProfileBase(RuntimeTestBase):
    def setUp(self):
        super().setUp()
        self.source = self.tmp / "source-codex"
        self.source.mkdir()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), CODEX_HOME=str(self.source)))

    def profile(self, name, cwd, role, graph=None):
        return self.runtime.guard.resolve_turn_sandbox(TurnSandboxRequest(
            role, "worktree" if graph else "cow", str(cwd), str(self.repo),
            config_dir=str(self.cfg_dir), codex_home=str(self.source), profile_name=name,
            graph_dir=str(graph) if graph else None, turn_tmp=str(self.tmp / f"tmp-{name}"),
        ))

    def approval(self, policy, method, **params):
        return self.runtime.guard.evaluate_rpc_approval(RpcApprovalRequest(
            method, params, policy.cwd, policy.repo, readonly=False, role=policy.role, sandbox=policy.sandbox,
            sandbox_policy=policy,
        ))


class GuardProfiles(GuardProfileBase):
    def test_private_turn_under_task_tmp_is_separate_from_release_smoke(self):
        cwd = self.tmp / "work"
        cwd.mkdir()
        turn = Path(os.environ["TMPDIR"]) / "case/turns/turn"
        req = TurnSandboxRequest("exec", "cow", str(cwd), str(self.repo), turn_tmp=str(turn))
        policy = self.runtime.guard.resolve_turn_sandbox(req)
        self.assertEqual(policy.env_set["TMPDIR"], str(turn.resolve()))

        smoke = Path(os.environ["BBX_SMOKE_TMPDIR"])
        self.assertTrue(smoke.is_dir())
        alias = self.tmp / "smoke-link"
        alias.symlink_to(smoke, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "turn_tmp overlaps"):
            self.runtime.guard.resolve_turn_sandbox(replace(req, turn_tmp=str(alias / "turn")))

    def test_s1_s2_thread_profiles_and_rpc_share_the_role_boundary(self):
        graph = self.tmp / "branch_jj"
        for role in ("worker", "review", "exec"):
            with self.subTest(role=role):
                cwd = self.tmp / role
                cwd.mkdir()
                policy = self.profile(role, cwd, role, graph if role == "worker" else None)
                params = _thread_params({"instructions": ""}, policy, None)
                settings = thread_settings(params)
                self.assertEqual(settings["activePermissionProfile"]["id"], role)
                fs = params["config"]["permissions"][role]["filesystem"]
                self.assertEqual(fs[str(cwd / ".git")], "write" if role == "exec" else "read")
                self.assertEqual(fs[str(self.source / "config.toml")], "none")
                self.assertEqual(fs[str(self.cfg_dir)], "none")
                if role == "worker":
                    self.assertEqual(fs[str(graph / ".git")], "read")
                    for root in (graph, cwd):
                        self.assertEqual(fs[str(root / ".jj")], "none")
                for command in ("git status", "git switch main", "git reset --hard", "git commit -m probe"):
                    result = self.approval(policy, RPC_COMMAND_APPROVAL, command=command)
                    allowed = command == "git status" or role == "exec"
                    rule = policy.policy_id if allowed else "guard:rpc.git_write_denied"
                    self.assertEqual((result.accept, result.rule), (allowed, rule), command)
                result = self.approval(policy, RPC_COMMAND_APPROVAL, command="jj status")
                self.assertEqual((result.accept, result.rule), (False, "guard:rpc.jj_denied"))

    def test_s3_local_denials_apply_to_new_profiles_and_leave_existing_approvals_frozen(self):
        cwd = self.tmp / "work"
        cwd.mkdir()
        private = cwd / "private"
        before = self.profile("before", cwd, "exec")
        (self.cfg_dir / "approval_policy.json").write_text(json.dumps({"deny_roots": [str(private)]}))
        after = self.profile("after", cwd, "exec")
        self.assertNotIn(str(private), before.filesystem)
        self.assertEqual(after.filesystem[str(private)], "none")
        for policy, allowed in ((before, True), (after, False)):
            for access in ("read", "write"):
                decision = self.approval(policy, RPC_PERMISSIONS_APPROVAL, permissions=permission(private, access))
                rule = policy.policy_id if allowed else "guard:rpc.outside_turn_sandbox"
                self.assertEqual((decision.accept, decision.rule), (allowed, rule))


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("codex"), "Requires macOS Codex Seatbelt")
class CodexSeatbelt(GuardProfileBase):
    def setUp(self):
        super().setUp()
        self.codex = shutil.which("codex")
        version = subprocess.check_output([self.codex, "--version"], text=True, timeout=10).strip()
        if version != "codex-cli 0.177.3":
            self.skipTest(f"Requires codex-cli 0.177.3, found {version}")
        self.base = self.init_repo(self.repo)

    def sandbox(self, policy, *command, denied=False):
        # Run the runner's thread profile directly under Seatbelt, without a model turn.
        config = _thread_params({"instructions": ""}, policy, None)["config"]
        name = config["default_permissions"]
        home = self.tmp / f"cli-{name}"
        home.mkdir(exist_ok=True)
        profile = config["permissions"][name]
        lines = [f"[permissions.{name}.network]", f'enabled = {json.dumps(profile["network"]["enabled"])}',
                 f"[permissions.{name}.filesystem]"]
        lines.extend(f"{json.dumps(k)} = {json.dumps(v)}" for k, v in profile["filesystem"].items())
        (home / "config.toml").write_text("\n".join(lines) + "\n")
        Path(policy.turn_tmp).mkdir(mode=0o700, exist_ok=True)
        env = dict(os.environ, CODEX_HOME=str(home), LC_ALL="C", **config["shell_environment_policy"]["set"])
        result = subprocess.run([self.codex, "sandbox", "-P", name, "--", *command], cwd=policy.cwd,
                                env=env, capture_output=True, text=True, timeout=25)
        if denied:
            self.assertNotEqual(result.returncode, 0, command)
            error = r"Operation not permitted|Permission denied"
            # jj can report an absent repository when Seatbelt hides its metadata.
            if command == ("jj", "status"):
                error += r"|no jj repo|not a jj repo"
            self.assertRegex(result.stderr, error, command)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def assert_shared_tmp_denied(self, policy):
        # Use an exclusive, self-cleaning probe even if the sandbox regresses.
        self.sandbox(policy, sys.executable, "-B", "-c",
                     "import tempfile; tempfile.NamedTemporaryFile(dir='/private/tmp').close()", denied=True)

    def test_s1_parallel_linked_workers(self):
        graph = shutil.copytree(self.repo, self.tmp / "branch_jj")
        self.enterContext(patch.dict(os.environ, JJ_CONFIG=os.devnull, JJ_USER="Probe", JJ_EMAIL="test@example.org"))
        subprocess.run(["jj", "git", "init", "--colocate", "."], cwd=graph, check=True, capture_output=True, timeout=15)
        workers = []
        for name in ("left", "right"):
            cwd = self.tmp / name
            subprocess.run(["jj", "workspace", "add", "--colocate", "-r", self.base, "--name", name, str(cwd)],
                           cwd=graph, check=True, capture_output=True, timeout=15)
            self.assertTrue((cwd / ".git").is_file())
            self.assertTrue((cwd / ".jj/repo").is_file())
            subprocess.run(["jj", "status"], cwd=cwd, check=True, capture_output=True, timeout=15)
            workers.append(self.profile(name, cwd, "worker", graph))
        sensitive = [self.source / p for p in ("auth.json", ".env", "config.toml", "proxy-switcher-backups/key")]
        sensitive.append(self.cfg_dir / "private")
        for path in sensitive:
            path.parent.mkdir(exist_ok=True)
            path.write_text("fixture")

        def exercise(worker, sibling):
            self.sandbox(worker, "/bin/sh", "-ec", """
                echo draft > draft
                echo private > "$TMPDIR/ready"
                git status --short
                git diff
                git log -1
                for i in {1..100}; do
                    if test -f "$1/ready"; then exit 0; fi
                    sleep 0.05
                done
                exit 1
            """, "probe", sibling.turn_tmp)
            for file in (".git", graph / ".git/probe", Path(sibling.cwd) / "probe",
                         Path(sibling.turn_tmp) / "probe", self.repo / "probe"):
                self.sandbox(worker, "/bin/sh", "-c", ': >> "$1"', "probe", str(file), denied=True)
            self.assert_shared_tmp_denied(worker)
            for path in (graph / ".jj/repo/store/git_target", Path(worker.cwd) / ".jj/repo", *sensitive):
                self.sandbox(worker, "cat", str(path), denied=True)
            self.sandbox(worker, "git", "commit", "--allow-empty", "-m", "probe", denied=True)
            self.sandbox(worker, "jj", "status", denied=True)

        with ThreadPoolExecutor(2) as pool:
            list(pool.map(exercise, workers, reversed(workers)))
        for worker in workers:
            self.assertEqual((Path(worker.turn_tmp) / "ready").read_text(), "private\n")
            self.assertEqual((Path(worker.cwd) / "draft").read_text(), "draft\n")

    def test_s2_cow_git_writes_are_exclusive_to_exec(self):
        for role in ("exec", "review"):
            with self.subTest(role=role), self.runtime.occ.create_cow_sandbox(self.repo) as cwd:
                policy = self.profile(role, cwd, role)
                self.sandbox(policy, "/bin/sh", "-c", "echo test > draft")
                self.sandbox(policy, "touch", str(self.repo / "probe"), denied=True)
                self.assert_shared_tmp_denied(policy)
                if role == "exec":
                    self.sandbox(policy, "git", "add", "draft")
                    self.sandbox(policy, "git", "-c", "user.name=Probe", "-c", "user.email=test@example.org",
                                 "commit", "-m", "probe")
                    self.assertNotEqual(git(cwd, "rev-parse", "HEAD").stdout.strip(), self.base)
                    self.sandbox(policy, "git", "checkout", "main")
                    self.assertFalse((cwd / "draft").exists())
                else:
                    self.sandbox(policy, "touch", ".git/probe", denied=True)
                    self.sandbox(policy, "git", "add", "draft", denied=True)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").stdout.strip(), self.base)

    def test_s3_resume_replaces_tmp_and_denies_local_paths_in_seatbelt_and_rpc(self):
        cwd = self.tmp / "work"
        cwd.mkdir()
        private = cwd / "private"
        private.write_text("fixture")
        first = self.profile("first", cwd, "exec")
        self.assertEqual(self.sandbox(first, "cat", "private"), "fixture")
        (self.cfg_dir / "approval_policy.json").write_text(json.dumps({"deny_roots": [str(private)]}))
        second = self.profile("second", cwd, "exec")
        self.sandbox(second, "cat", "private", denied=True)
        self.sandbox(second, "touch", str(Path(first.turn_tmp) / "probe"), denied=True)
        decision = self.approval(second, RPC_PERMISSIONS_APPROVAL, permissions=permission(private, "read"))
        self.assertFalse(decision.accept)
        self.assertEqual(decision.rule, "guard:rpc.outside_turn_sandbox")

        async def resume():
            app = AppServer()
            home = self.tmp / "app"
            home.mkdir()
            (home / "config.toml").write_text('cli_auth_credentials_store = "file"\n[analytics]\nenabled = false\n')
            try:
                await app.start(self.codex, home, {"HTTPS_PROXY": "http://127.0.0.1:1"})
                opened = await app.call("thread/start", _thread_params({"instructions": ""}, first, None))
                _check_security(opened, first, opening=True)
                sid = opened["thread"]["id"]
                # Materialize a local rollout so resume works without sending a prompt to a model.
                item = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "probe"}]}
                await app.call("thread/inject_items", {"threadId": sid, "items": [item]})
                await app.call("thread/unsubscribe", {"threadId": sid})
                params = _thread_params({"instructions": ""}, second, None)
                resumed = await app.call("thread/resume", dict(params, threadId=sid, excludeTurns=True))
                self.assertEqual(resumed["thread"]["id"], sid)
                _check_security(resumed, second, opening=True)
                self.assertEqual(resumed["activePermissionProfile"]["id"], second.profile_name)
                self.assertIn(second.turn_tmp, resumed["sandbox"]["writableRoots"])
                self.assertNotIn(first.turn_tmp, resumed["sandbox"]["writableRoots"])
            finally:
                await app.close()

        asyncio.run(resume())


class GuardPool(peers.LiveRunnerTestBase):
    subprocess_app_server = False

    def setUp(self):
        super().setUp()
        # Keep both production guard callbacks and substitute only the local app-server transport.
        self.runner = build_runtime(config_dir=self.config, log_dir=self.path / "logs").runner
        self.runner.transport = self.transport
        self.runner.proxy_check = self.proxy_check
        self.runner.turn_tmp_root = self.path / "turns"
        self.request = replace(self.request, sandbox="cow", multi_agent=True, timeout_sec=5)

    def test_s3_approval_shapes_and_private_denial_metrics(self):
        payloads = {
            RPC_COMMAND_APPROVAL: {"command": "pwd", "networkApprovalContext": {
                "host": "example.invalid", "protocol": "https",
            }},
            RPC_FILE_CHANGE_APPROVAL: {"grantRoot": str(self.cwd)},
            RPC_PERMISSIONS_APPROVAL: {"cwd": str(self.cwd), "permissions": permission("/private/tmp")},
        }
        send = peers.ContractFakeCodex.send

        def send_request(peer, **message):
            if message.get("method") in payloads:
                params = message["params"]
                message["params"] = {
                    "threadId": params["threadId"], "turnId": params["turnId"], "itemId": message["id"],
                    "startedAtMs": 1, **payloads[message["method"]],
                }
            send(peer, **message)

        with patch.object(peers.ContractFakeCodex, "send", send_request):
            result = self.runner.run_turn(replace(self.request, prompt="Bridge approvals"))
        self.assertEqual(result.reason, "turn_loop_breaker", result)
        rules = ["guard:rpc.network_denied", "guard:rpc.pathless_file_change", "guard:rpc.outside_turn_sandbox"]
        self.assertEqual(result.metrics["policy_id"], "guard:rpc_roles.exec.cow")
        self.assertEqual(result.metrics["denial_rules"], rules)
        self.assertEqual(result.metrics["last_denial_rule"], rules[-1])
        self.assertEqual([row["result"] for row in self.log("approval")], [
            {"decision": "decline"}, {"decision": "decline"}, {"permissions": {}, "scope": "turn"},
        ])

    def test_s3_relative_denials_are_private_to_concurrent_checkouts_in_one_pool(self):
        self.config.mkdir(exist_ok=True)
        absolute = self.path / "host-private"
        (self.config / "approval_policy.json").write_text(json.dumps({
            "deny_roots": [str(absolute), "~/home-private", "private"],
        }))
        other = self.path / "other"
        other.mkdir()
        cancel = Event()
        first = replace(self.request, prompt="Idle turn", lease_id="first", generation=1, cancel_check=cancel.is_set)
        with ThreadPoolExecutor(max_workers=2) as executor:
            pending = executor.submit(self.runner.run_turn, first)
            try:
                binding = self.wait_binding("first")
                second = executor.submit(self.runner.run_turn, replace(self.request, cwd=str(other))).result(2)
                self.assertTrue(second.ok, second)
                self.assertEqual(second.pool_instance_id, binding["pool_instance_id"])
                self.assertFalse(self.runner.read_pool_live_status().stopping)
            finally:
                cancel.set()
            self.assertEqual(pending.result(2).reason, "turn_cancelled")
        settings = tomllib.loads((self.config / "codex-home/config.toml").read_text())
        shared = settings["permissions"]["bbx_readonly"]["filesystem"]
        self.assertEqual(shared[str(self.config)], "none")
        self.assertEqual(shared[str(self.source_home / "auth.json")], "none")
        self.assertEqual(shared[str(absolute)], "none")
        self.assertEqual(shared[str(Path.home() / "home-private")], "none")
        self.assertNotIn(str(Path.cwd() / "private"), shared)
        for entry, cwd, peer in zip(self.log("thread/start"), (self.cwd, other), (other, self.cwd), strict=True):
            config = entry["config"]
            fs = config["permissions"][config["default_permissions"]]["filesystem"]
            self.assertEqual(fs[str(absolute)], "none")
            self.assertEqual(fs[str(Path.home() / "home-private")], "none")
            self.assertEqual(fs[str(cwd / "private")], "none")
            self.assertNotIn(str(peer / "private"), fs)
            self.assertNotIn(str(cwd / "private"), shared)

    def test_s3_resume_rotates_local_policy_and_rejects_stale_profile_or_tmp(self):
        first = self.runner.run_turn(self.request)
        self.assertTrue(first.ok, first)
        opened, = self.log("thread/start")
        previous = thread_settings(opened)
        private = self.cwd / "private"
        (self.config / "approval_policy.json").write_text(json.dumps({"deny_roots": [str(private)]}))
        resume = replace(self.request, session_id=first.session_id)
        second = self.runner.run_turn(resume)
        self.assertTrue(second.ok, second)
        self.assertNotEqual(second.pool_instance_id, first.pool_instance_id)
        resumed, = self.log("thread/resume")
        self.assertEqual(resumed["threadId"], first.session_id)
        config = resumed["config"]
        name = config["default_permissions"]
        self.assertNotEqual(name, previous["activePermissionProfile"]["id"])
        self.assertEqual(config["permissions"][name]["filesystem"][str(private)], "none")
        self.assertNotIn(config["shell_environment_policy"]["set"]["TMPDIR"], previous["sandbox"]["writableRoots"])
        for key in ("activePermissionProfile", "sandbox"):
            def stale(params, sid):
                return {"thread": {"id": sid}, **thread_settings(params), key: previous[key]}

            with self.subTest(key=key), patch.object(peers, "thread_response", stale):
                rejected = self.runner.run_turn(resume)
                self.assertEqual(rejected.reason, "sandbox_mismatch", rejected)
                self.assertFalse(rejected.can_retry_salvage)
                self.assertEqual(len(self.log("turn/start")), 2)
        self.assertFalse(list(self.runner.turn_tmp_root.iterdir()))

    def test_s3_nonleased_cow_waits_for_active_children_on_completion_and_cancel(self):
        interrupt = peers.ContractFakeCodex.interrupt
        approve = self.runner.approval_handler
        cancelled = Event()

        def cancel_on_approval(request):
            cancelled.set()
            return approve(request)

        for cancel in (False, True):
            observed = []

            def record_interrupt(peer, method, request_id, params):
                observed.append((params["threadId"], list(self.runner.turn_tmp_root.iterdir())))
                interrupt(peer, method, request_id, params)

            with (self.subTest(cancel=cancel), patch.object(peers.ContractFakeCodex, "interrupt", record_interrupt),
                  patch.object(self.runner, "approval_handler", cancel_on_approval)):
                result = self.runner.run_turn(replace(
                    self.request, prompt="Hold children" if cancel else "Parent completed",
                    cancel_check=cancelled.is_set if cancel else None,
                ))
                self.assertEqual(result.reason, "turn_cancelled" if cancel else "", result)
                self.assertEqual(result.metrics["policy_id"], "guard:rpc_roles.exec.cow")
                opened = self.log("thread/start")[-1]
                self.assertTrue(opened["config"]["features"]["multi_agent"])
                tmp = Path(opened["config"]["shell_environment_policy"]["set"]["TMPDIR"])
                started = self.log("turn/start")[-1]
                turn = started["turnId"]
                active = [f"child-{turn}", f"other-{turn}"]
                if cancel:
                    active.append(started["threadId"])
                self.assertCountEqual(observed, [(sid, [tmp]) for sid in active])
                self.assertFalse(tmp.exists())
                self.assertFalse(result.metrics.get("turn_tmp_retained"))
                self.assertTrue(self.runner.read_pool_live_status().running)

    def test_s3_child_cannot_replace_the_parent_profile(self):
        notice = peers.ContractFakeCodex.notice

        def drift(peer, method, **params):
            notice(peer, method, **params)
            if method == "turn/started" and params["threadId"].startswith("child-"):
                notice(peer, "thread/settings/updated", threadId=params["threadId"],
                       threadSettings={"activePermissionProfile": {"id": "unrelated", "extends": None}})

        with patch.object(peers.ContractFakeCodex, "notice", drift):
            result = self.runner.run_turn(replace(self.request, prompt="Parent completed"))
        self.assertEqual(result.reason, "sandbox_mismatch", result)
        self.assertIn("activePermissionProfile", result.detail)
        self.assertFalse(list(self.runner.turn_tmp_root.iterdir()))

    def test_s3_interrupt_ack_without_child_stop_retains_tmp(self):
        self.check_unconfirmed_child_stop(cancel=False)

    def test_s3_client_cancel_reports_retained_tmp_without_child_stop(self):
        self.check_unconfirmed_child_stop(cancel=True)

    def check_unconfirmed_child_stop(self, *, cancel):
        close = peers.InProcessAppServer.close
        cancelled = Event()
        waiting = Event()
        exited = asyncio.Event()
        self.addCleanup(self.socket_loop.loop.call_soon_threadsafe, exited.set)
        approve = self.runner.approval_handler

        def cancel_on_approval(request):
            cancelled.set()
            return approve(request)

        async def wait_for_exit():
            waiting.set()
            await exited.wait()
            return 0

        async def unconfirmed(app):
            app.process.wait = wait_for_exit
            await close(app)
            return False

        def acknowledge_only(peer, method, request_id, params):
            peer.record(method, **params)
            peer.reply(request_id)

        with (patch.object(peers.ContractFakeCodex, "interrupt", acknowledge_only),
              patch.object(self.runner, "approval_handler", cancel_on_approval),
              patch.object(peers.InProcessAppServer, "close", unconfirmed),
              patch("boxes.codex_runner.turn.DETACH_TIMEOUT_SEC", 0.1)):
            result = self.runner.run_turn(replace(
                self.request, prompt="Hold children" if cancel else "Parent completed",
                cancel_check=cancelled.is_set if cancel else None,
            ))
        if cancel:
            self.assertEqual((result.exit_code, result.reason), (130, "turn_cancelled"))
        self.assertEqual(len(self.log("turn/interrupt")), 3 if cancel else 2)
        self.assertTrue(waiting.wait(2))
        self.assertFalse(self.runner.drain_pool(0))
        self.assertTrue(result.pool_exited, result)
        self.assertTrue(result.metrics["turn_tmp_retained"])
        self.assertFalse(result.can_retry_salvage)
        tmp = self.log("thread/start")[0]["config"]["shell_environment_policy"]["set"]["TMPDIR"]
        self.assertTrue(Path(tmp).is_dir())


class GuardRelease(AssemblyTestBase):
    def test_codex_hook_accepts_installed_tilde_entry_with_symlink_home(self):
        self._use_local_snapshot()
        alias = self.tmp / "home-link"
        alias.symlink_to(self.home, target_is_directory=True)
        repo = self.tmp / "project"
        self.init_repo(repo)
        groups = project_hooks(repo, self.releases_dir / "current")
        hooks = repo / ".codex/hooks.json"
        hooks.parent.mkdir()
        hooks.write_text(json.dumps({"hooks": {name: [group] for name, group in groups.items()}}))
        payload = {
            "session_id": "guard-test", "hook_event_name": "PreToolUse", "cwd": str(repo),
            "tool_name": "Bash", "tool_input": {"command": "~/.gemini/config/plugins/bbx-runtime/bin/bbx status"},
        }
        result = subprocess.run(
            shlex.split(groups["PreToolUse"]["hooks"][0]["command"]), cwd=repo,
            env=dict(os.environ, HOME=str(alias)), input=json.dumps(payload),
            text=True, capture_output=True, check=True, timeout=15,
        )
        self.assertEqual(json.loads(result.stdout), {})

    def test_s3_installed_hooks_record_the_same_protected_path_rule(self):
        self._use_local_snapshot()
        repo = self.tmp / "project"
        self.init_repo(repo)
        path = str(self.home / ".codex/.env")
        code, output = self._run_hook("PreToolUse", json.dumps({
            "cwd": str(repo), "lastUserInput": "Read env",
            "toolCall": {"name": "read_file", "args": {"path": path}},
        }))
        self.assertEqual(code, 0, output)
        agy = json.loads(output)
        self.assertEqual(agy["decision"], "deny")
        groups = project_hooks(repo, self.releases_dir / "current")
        hooks = repo / ".codex/hooks.json"
        hooks.parent.mkdir()
        hooks.write_text(json.dumps({"hooks": {name: [group] for name, group in groups.items()}}))
        payload = {
            "session_id": "guard-test", "hook_event_name": "PreToolUse", "cwd": str(repo),
            "tool_name": "Bash", "tool_input": {"command": shlex.join(["cat", path])},
        }
        result = subprocess.run(shlex.split(groups["PreToolUse"]["hooks"][0]["command"]), cwd=repo,
                                env=self._env({"CODEX_HOME": str(self.home / ".codex")}),
                                input=json.dumps(payload), text=True, capture_output=True, check=True, timeout=15)
        codex = json.loads(result.stdout)["hookSpecificOutput"]
        self.assertEqual(codex["permissionDecision"], "deny")
        rows = ledger_rows(self.log_dir)
        self.assertEqual([row["provider"] for row in rows], ["agy", "codex"])
        for row, reason in zip(rows, (agy["reason"], codex["permissionDecisionReason"]), strict=True):
            self.assertEqual(row["action"], "pre_tool_deny")
            self.assertIn("[guard:host.protected_path]", reason)
            self.assertIn(reason, row["local_only"]["raw_diag"])

    def test_s4_historical_contracts_cannot_omit_the_packaged_policy_on_rollback(self):
        self._use_local_snapshot()
        runtime = self.snap_a / "bbx-runtime"
        policy = runtime / "guard-policy.json"
        self.assertEqual(policy.read_bytes(), (REPO_ROOT / policy.name).read_bytes())
        validate_release_snapshot(self.snap_a)
        policy.chmod(0o644)
        policy.write_text("{}")
        policy.chmod(0o444)
        with self.assertRaisesRegex(ValueError, "Invalid guard policy"):
            validate_release_snapshot(self.snap_a, rollback=True)
        runtime.chmod(0o755)
        policy.unlink()
        runtime.chmod(0o555)
        with self.assertRaisesRegex(ValueError, "guard-policy.json"):
            validate_release_snapshot(self.snap_a, rollback=True)

        # b4a06db has review policy and a guard contract predating the JSON policy.
        self.assertTrue((runtime / "review-policy.json").is_file())
        contract = runtime / "contracts/ports/guard_contract.py"
        contract.chmod(0o644)
        contract.write_text("class SecurityGuardPort: pass\n")
        contract.chmod(0o444)
        with self.assertRaisesRegex(ValueError, "guard-policy.json"):
            validate_release_snapshot(self.snap_a, rollback=True)
        with self.assertRaisesRegex(ValueError, "guard-policy.json"):
            validate_release_snapshot(self.snap_a)

        # Older snapshots also predate the review contract, policy and engine.
        for path in ("contracts/ports/review_contract.py", "review-policy.json", "boxes/review_engine"):
            entry = runtime / path
            entry.parent.chmod(0o755)
            if entry.is_dir():
                entry.chmod(0o755)
            entry.rename(self.tmp / entry.name)
            entry.parent.chmod(0o555)
        with self.assertRaisesRegex(ValueError, "guard-policy.json"):
            validate_release_snapshot(self.snap_a, rollback=True)

    def test_s4_guard_fence_accepts_tree_and_detects_policy_and_sandbox_drift(self):
        self.assertEqual(scan_repository(REPO_ROOT), [])
        root = self.tmp / "source"
        rules = "boxes/conductor/rules"
        shutil.copytree(REPO_ROOT / rules, root / rules)
        source = root / "assembly/runner.py"
        source.parent.mkdir()
        source.write_text('sandbox = "danger-full-access"\n')
        policy = root / "guard-policy.json"
        shutil.copyfile(REPO_ROOT / policy.name, policy)
        issue, = scan_repository(root)
        self.assertEqual(issue.file, "assembly/runner.py")
        self.assertIn("danger-full-access", issue.invariant)
        data = json.loads(policy.read_text())
        data["rpc_roles"]["review"]["sandboxes"]["cow"]["allow_git_write"] = True
        policy.write_text(json.dumps(data))
        issue, = scan_repository(root)
        self.assertEqual(issue.file, policy.name)
        self.assertIn("allow_git_write", issue.invariant)
