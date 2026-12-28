"""Exercise deputy authorization, lease transitions and delivery through the assembled runtime."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
from threading import Event
from unittest.mock import patch

from assembly.runtime_hook import handle_pre_tool_use
from boxes.worktree_occ import _verify
from contracts.cli.cli_contract import mcp_args_to_cli_argv
from contracts.ports.runner_contract import PoolBinding, StopConfirmation, TurnResult
from tests.assembly._assembly_test_base import ALIGNED_ISSUES, PASS, RuntimeTestBase
from tests.assembly.fixtures import change, git
from tests.contracts._occ_test_base import complete
from vocab import BbxError


TRUNK = "feat/plan"


class DeputyScenarios(RuntimeTestBase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.repo = self.tmp / "project"
        self.base = self.init_repo(self.repo, {"src/api": "stable\n", "src/private": "private\n"})
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        # Drive the issued tickets in process so the runner can inject pool and turn events.
        self.enterContext(patch("assembly.bbx_cli.launch_jobs"))
        self.parent = self.branch(TRUNK, "--protect", "src/api")
        self.lead = f'[SUBAGENT_LOCK role=squad_lead branch={TRUNK} repo="{self.repo}" protect=src/api]'

    def cli(self, command, *args, error=None):
        result = self._local_bbx(self.runtime, command, str(self.repo), *args, expected_code=1 if error else 0)
        if error:
            self.assertEqual(result["code"], error, result)
        return result

    def branch(self, name, *options, gate="test -s src/api"):
        receipt = self.cli("branch", "--branch", name, "--goal", f"Deliver {name}", "--gate", gate,
                           *options)
        return Path(receipt["child_wt"])

    def delegate(self, action, branch, *args, error=None):
        return self.cli("delegate", "--action", action, "--branch", branch, *args, error=error)

    def open_deputy(self, branch=TRUNK, *, name="ui", allow="src/**", gate="test -s src/ui", pin=None):
        pins = ("--read-pins", pin) if pin else ()
        result = self.delegate("open", branch, "--deputy-id", name, "--allow", allow, "--protect", "src/private",
                               "--goal", "Deliver UI", "--gate", gate, *pins)
        self.assertEqual((result["state"], result["generation"], result["child_branch"]),
                         ("ACTIVE", 1, f"{branch}--dep-{name}"))
        return result

    def status(self, branch):
        return next(row for row in self.cli("status")["branches"] if row["branch"] == branch)

    def tool(self, lock, name, args, rule=None):
        payload = {"workspace": str(self.repo), "cwd": str(self.repo), "lastUserInput": lock,
                   "toolCall": {"name": name, "args": args}}
        result = handle_pre_tool_use(json.dumps(payload), self.runtime)
        self.assertEqual(result["decision"], "deny" if rule else "allow", (name, args, result))
        if rule:
            self.assertIn(f"[guard:{rule}]", result["reason"], result)

    def submit(self, branch, path, error=None, *, lock=None, rule=None):
        request_id, intent, verify = f"{branch}-{path}", f"Add {path}", f"test -s {path}"
        if lock:
            self.tool(lock, "bbx_submit", {
                "repo": str(self.repo), "branch": branch, "request_id": request_id,
                "allow": [path], "intent": intent, "verify_cmd": verify,
            }, rule)
        receipt = self.cli("submit", "--branch", branch, "--request-id", request_id,
                           "--allow", path, "--intent", intent, "--verify-cmd", verify, error=error)
        if not error:
            ticket, = receipt["tickets"]
            return ticket

    @staticmethod
    def worker(request, *, request_id):
        path, = json.loads(request.prompt)["scope"]["allowed"]
        return complete(request, path, contents={path: "delivered\n"})

    @contextmanager
    def pending_turn(self, ticket):
        """Pause a bound worker before returning its result to the job host."""
        started, resume = Event(), Event()

        def delayed(request, *, request_id):
            request.on_pool_binding(PoolBinding("pool", "thread", "turn", request.lease_id, request.generation))
            result = self.worker(request, request_id=request_id)
            started.set()
            if not resume.wait(30):
                raise TimeoutError("Worker did not resume")
            return result

        with patch.object(self.runtime.runner, "run_turn", side_effect=delayed), ThreadPoolExecutor(1) as pool:
            job = pool.submit(self._run_ticket, self.repo, ticket)
            try:
                self.assertTrue(started.wait(30), "Worker did not bind its turn")
                yield job
            finally:
                resume.set()

    def absorb(self, ticket):
        result = self.cli("wait", "--branch", ticket["branch"], "--lease-ids", ticket["lease_id"], "--timeout-sec", "0")
        self.assertEqual((result["state"], result["verify"]["ok"]), ("ABSORBED", True))
        return result["landed_oid"]

    def review(self, branch, tip):
        with patch.object(self.runtime.runner, "run_turn", return_value=PASS) as model:
            receipt = self.cli("review", "--branch", branch)
        model.assert_called_once()
        prompt = json.loads(model.call_args.args[0].prompt)
        self.assertEqual((receipt["review_mode"], prompt["review_mode"]), ("trunk_final", "trunk_final"))
        self.assertEqual((receipt["verdict"], receipt["reviewed_sha"], prompt["head_sha"]), ("PASS", tip, tip))
        self.assertEqual(self.status(branch)["review_status"], "FRESH")
        return prompt["scope"]

    def test_2_s1_issued_lock_enforces_role_scope_and_parent_ownership(self):
        opened = self.open_deputy()
        child, lock, wt = opened["child_branch"], opened["lock_header"], Path(opened["child_wt"])
        target = {"repo": str(self.repo), "branch": child}
        merge = {**target, "verified_sha": self.base}
        launch = {"TypeName": "bbx-deputy-lead", "Prompt": lock + "\nDeliver UI"}
        self.tool(self.lead, "invoke_subagent", launch)
        self.tool(self.lead, "invoke_subagent", {**launch, "TypeName": "self"}, "host.subagent_role_denied")
        self.tool(lock, "invoke_subagent", launch, "deputy.spawn_denied")
        self.tool(self.lead, "bbx_merge_branch", merge)
        self.branch("feat/other")
        other = self.open_deputy("feat/other")
        self.tool(self.lead, "bbx_merge_branch", {**merge, "branch": other["child_branch"]}, "host.bbx_role_denied")
        for name, args in (
            ("bbx_review", target), ("bbx_merge_branch", merge), ("bbx_merge_main", merge),
            ("bbx_delegate", {**target, "branch": TRUNK, "action": "open", "deputy_id": "nested", "allow": ["src/ui"],
                              "goal": "Nested", "gate": "true"}),
        ):
            with self.subTest(tool=name):
                self.tool(lock, name, args, "deputy.bbx_role_denied")
        with self.assertRaises(BbxError) as nested:
            self.runtime.occ.open_delegation(self.repo, branch=child, deputy_id="nested", allow=("src/ui",),
                                             goal="Nested", gate="true")
        self.assertEqual(nested.exception.code, "DELEGATION_DEPTH_EXCEEDED")
        for command in ("git merge main", "git push origin HEAD"):
            self.tool(lock, "run_command", {"cwd": str(wt), "commandLine": command}, "deputy.git_denied")

        submit = {**target, "request_id": "ui", "intent": "Add UI", "verify_cmd": opened["gate"]}
        for path, rule in (("other", "deputy.outside_allow"), ("src/api", "deputy.protect"),
                           ("src/private", "deputy.protect"), ("src/ui", None)):
            with self.subTest(path=path):
                self.tool(lock, "edit_file", {"TargetFile": str(wt / path)}, rule)
                self.tool(lock, "bbx_submit", {**submit, "allow": [path]}, rule)
        self.tool(lock, "bbx_wait", {**target, "lease_ids": ["ui"]})
        for command in ("git add src/ui && git commit -m wire", opened["gate"]):
            self.tool(lock, "run_command", {"cwd": str(wt), "commandLine": command})
        self.tool(self.lead, "edit_file", {"path": str(self.parent / "src/ui")}, "host.branch_protect")

    def test_2_s1_reserved_branch_cannot_be_an_ordinary_parent_or_open_a_deputy(self):
        contract = ("--goal", "Nested", "--gate", "true")
        for reserved in ("feat/plan--dep-unregistered", self.open_deputy()["child_branch"]):
            self.cli("branch", "--branch", reserved, *contract, error="DELEGATION_MANAGED")
            self.cli("branch", "--branch", "feat/nested", "--base", reserved, *contract,
                     error="DELEGATION_DEPTH_EXCEEDED")
            with self.assertRaises(ValueError):
                mcp_args_to_cli_argv("delegate", dict(repo=str(self.repo), action="open", branch=reserved,
                                                      deputy_id="child", allow=["src/ui"], goal="UI", gate="true"))
            error = self._local_bbx(self.runtime, "delegate", str(self.repo), "--action", "open",
                                    "--branch", reserved, "--deputy-id", "child", "--allow", "src/ui",
                                    *contract, expected_code=2)
            self.assertEqual(error["code"], "INVALID_ARGUMENTS")

    def test_2_s1_deputy_runs_frozen_gate_with_internal_cd(self):
        gate = "cd src && python3 -B -m unittest"
        opened = self.open_deputy(gate=gate)
        lock, cwd = opened["lock_header"], opened["child_wt"]
        self.assertEqual(opened["gate"], gate)
        (Path(cwd) / "src/test_gate.py").write_text(
            "from pathlib import Path\n"
            "import unittest\n"
            "class Gate(unittest.TestCase):\n"
            "    def test_directory(self):\n"
            "        self.assertEqual(Path('api').read_text(), 'stable\\n')\n"
        )
        self.tool(lock, "run_command", {"cwd": cwd, "commandLine": gate})
        result = subprocess.run(gate, shell=True, cwd=cwd, capture_output=True, text=True, check=True)
        self.assertIn("Ran 1 test", result.stderr)
        self.tool(lock, "run_command", {"cwd": cwd, "commandLine": gate + " -v"}, "host.branch_protect")
        self.delegate("abort", opened["child_branch"])

        for name, command, rule in (
            ("escape", gate + " && cd ../.. && pwd", "host.protected_path"),
            ("outside", gate + " && touch ../outside", "deputy.outside_allow"),
            ("protected", gate + " && touch private", "deputy.protect"),
            ("merge", gate + " && git merge main", "deputy.git_denied"),
        ):
            with self.subTest(command=command):
                opened = self.open_deputy(name=name, gate=command)
                try:
                    self.tool(opened["lock_header"], "run_command",
                              {"cwd": opened["child_wt"], "commandLine": opened["gate"]}, rule)
                finally:
                    self.delegate("abort", opened["child_branch"])

    def test_2_s1_frozen_shell_gate_runs_in_child_and_checks_nested_commands(self):
        gate = "sh -c 'git status'"
        opened = self.open_deputy(gate=gate)
        lock, cwd = opened["lock_header"], opened["child_wt"]
        self.assertEqual(opened["gate"], gate)
        self.tool(lock, "run_command", {"cwd": cwd, "commandLine": gate})
        result = subprocess.run(gate, shell=True, cwd=cwd, capture_output=True, text=True, check=True)
        self.assertIn(opened["child_branch"], result.stdout)
        self.tool(lock, "run_command", {"cwd": cwd, "commandLine": "sh -c 'git diff'"}, "host.branch_protect")
        self.delegate("abort", opened["child_branch"])

        for name, script, rule in (
            ("merge", "git merge main", "deputy.git_denied"),
            ("outside", "touch outside", "deputy.outside_allow"),
            ("protected", "touch src/private", "deputy.protect"),
        ):
            with self.subTest(script=script):
                opened = self.open_deputy(name=name, gate=f"sh -c '{script}'")
                self.tool(opened["lock_header"], "run_command",
                          {"cwd": opened["child_wt"], "commandLine": opened["gate"]}, rule)
                self.delegate("abort", opened["child_branch"])

    def test_issued_deputy_lock_preserves_unquoted_angle_bracket(self):
        opened = self.delegate("open", TRUNK, "--deputy-id", "ui", "--allow", "src/**", "--protect", "src/a>b",
                               "--goal", "Deliver UI", "--gate", "test -s src/ui")
        lock, wt = opened["lock_header"], Path(opened["child_wt"])
        self.assertTrue(lock.endswith(" protect=src/api,src/a>b]"), lock)
        self.tool(self.lead, "invoke_subagent", {"TypeName": "bbx-deputy-lead", "Prompt": lock + "\nDeliver UI"})
        self.tool(lock, "edit_file", {"path": str(wt / "src/a>b")}, "deputy.protect")
        self.tool(lock, "edit_file", {"path": str(wt / "src/ui")})

    def test_deputy_lock_and_snapshot_share_the_protection_budget(self):
        protect = ",".join(f"src/p{i}" for i in range(600))
        opened = self.delegate("open", TRUNK, "--deputy-id", "ui", "--allow", "src/**", "--protect", protect,
                               "--goal", "Deliver UI", "--gate", "test -s src/ui")
        lock, wt = opened["lock_header"], Path(opened["child_wt"])
        self.assertIn("src/p599", lock)
        self.tool(lock, "edit_file", {"path": str(wt / "src/ui")})
        self.tool(lock, "edit_file", {"path": str(wt / "src/p599")}, "deputy.protect")
        self.submit(opened["child_branch"], "src/ui", lock=lock)

    def test_2_s1_accented_path_is_reserved_for_deputy_across_tools_submit_and_merge(self):
        path = "src/é.py"
        opened = self.open_deputy(allow="src/e*.py", gate=f"test -s {path}")
        child, lock, wt = opened["child_branch"], opened["lock_header"], Path(opened["child_wt"])
        for spelling in (path, "src/e\u0301.py"):
            with self.subTest(path=spelling):
                self.tool(self.lead, "edit_file", {"path": str(self.parent / spelling)}, "host.branch_protect")
                self.tool(lock, "edit_file", {"path": str(wt / spelling)})
        self.submit(TRUNK, path, error="SCOPE_CONFLICT", lock=self.lead, rule="host.branch_protect")
        ticket = self.submit(child, path, lock=lock)
        with patch.object(self.runtime.runner, "run_turn", side_effect=self.worker):
            self._run_ticket(self.repo, ticket)
        self.cli("merge-branch", child, self.absorb(ticket))
        self.assertEqual((self.parent / path).read_text(), "delivered\n")

    def test_2_s1_root_file_scope_agrees_across_tools_submit_and_merge(self):
        for name, scope, path, allowed in (
            ("glob", "test_?.py", "test_a.py", False),
            ("explicit", "test_b.py", "test_b.py", True),
            ("all", "**", "test_c.py", True),
        ):
            with self.subTest(scope=scope):
                opened = self.open_deputy(name=name, allow=scope, gate=f"test -s {path}")
                child, lock, wt = opened["child_branch"], opened["lock_header"], Path(opened["child_wt"])
                rule = None if allowed else "deputy.outside_allow"
                for tool in ("edit_file", "write_file"):
                    self.tool(lock, tool, {"TargetFile": str(wt / path)}, rule)
                if allowed:
                    ticket = self.submit(child, path, lock=lock)
                    with patch.object(self.runtime.runner, "run_turn", side_effect=self.worker):
                        self._run_ticket(self.repo, ticket)
                    self.cli("merge-branch", child, self.absorb(ticket))
                    self.assertEqual((self.parent / path).read_text(), "delivered\n")
                else:
                    self.submit(child, path, error="OUTSIDE_DELEGATION_SCOPE", lock=lock, rule=rule)
                    tip = change(wt, path)
                    self.cli("merge-branch", child, tip, error="GIT_FENCE_DENY")
                    self.assertFalse((self.parent / path).exists())
                    self.delegate("abort", child)

    def test_submit_checks_wildcard_product_per_delegation(self):
        for name in ("a", "b"):
            self.open_deputy(name=name, allow=",".join(f"src/{name}{i:03}.txt" for i in range(600)))
        patterns = [f"src/c{i:03}*.txt" for i in range(50)]
        args = {"repo": str(self.repo), "branch": TRUNK, "request_id": "free", "allow": patterns,
                "intent": "Add files", "verify_cmd": "test -s src/api"}
        self.tool(self.lead, "bbx_submit", args)
        self.cli("submit", "--branch", TRUNK, "--request-id", "free", "--allow", ",".join(patterns),
                 "--intent", args["intent"], "--verify-cmd", args["verify_cmd"])
        self.submit(TRUNK, "src/b599.txt", error="SCOPE_CONFLICT", lock=self.lead, rule="host.branch_protect")

    def test_2_s2_shrink_releases_only_the_disjoint_glob_for_parent_submit(self):
        ui, api = "tests/test_ui_*.py", "tests/test_api_*.py"
        opened = self.open_deputy(allow=f"{ui},{api}")
        self.submit(TRUNK, api, error="SCOPE_CONFLICT", lock=self.lead, rule="host.branch_protect")
        shrunk = self.delegate("shrink", opened["child_branch"], "--allow", ui)
        self.assertEqual(shrunk["write_scope"], [ui])
        self.submit(TRUNK, ui, error="SCOPE_CONFLICT", lock=self.lead, rule="host.branch_protect")
        self.submit(TRUNK, api, lock=self.lead)

    def test_2_s2_shrink_returns_only_untouched_paths_while_worker_runs(self):
        opened = self.open_deputy(allow="src/done,src/ui,src/free,src/dirty")
        child, wt = opened["child_branch"], Path(opened["child_wt"])
        change(wt, "src/done")
        (wt / "src/dirty").touch()
        self.submit(TRUNK, "src/free", error="SCOPE_CONFLICT")
        ticket = self.submit(child, "src/ui")
        with self.pending_turn(ticket) as job:
            for scope in ("src/**", ",".join(opened["write_scope"]), "src/ui,src/dirty",
                          "src/done,src/dirty", "src/done,src/ui"):
                with self.subTest(scope=scope):
                    self.delegate("shrink", child, "--allow", scope, error="SCOPE_SHRINK_DENIED")
            keep = ["src/done", "src/ui", "src/dirty"]
            self.tool(opened["lock_header"], "bbx_delegate", {
                "repo": str(self.repo), "branch": child, "action": "shrink", "allow": keep,
            })
            result = self.delegate("shrink", child, "--allow", ",".join(keep))
            self.assertEqual((result["write_scope"], result["generation"], result["gate"]), (keep, 1, opened["gate"]))
            self.tool(opened["lock_header"], "edit_file", {"path": str(wt / "src/free")}, "deputy.outside_allow")
            self.tool(self.lead, "edit_file", {"path": str(self.parent / "src/free")})
            self.submit(child, "src/free", error="OUTSIDE_DELEGATION_SCOPE")
            parent_ticket = self.submit(TRUNK, "src/free")
            self.submit(TRUNK, "src/ui", error="SCOPE_CONFLICT")
        job.result()
        (wt / "src/dirty").unlink()
        self.absorb(ticket)
        with patch.object(self.runtime.runner, "run_turn", side_effect=self.worker):
            self._run_ticket(self.repo, parent_ticket)
        self.absorb(parent_ticket)
        self.assertEqual((self.parent / "src/free").read_text(), "delivered\n")
        self.assertEqual((wt / "src/ui").read_text(), "delivered\n")

    def test_2_s2_escalation_fences_late_turn_and_takeover_replays_only_verified_slices(self):
        opened = self.open_deputy(gate="test -s src/third")
        child, wt = opened["child_branch"], Path(opened["child_wt"])
        with patch.object(self.runtime.runner, "run_turn", side_effect=self.worker):
            for path in ("src/first", "src/second"):
                ticket = self.submit(child, path)
                self._run_ticket(self.repo, ticket)
                tip = self.absorb(ticket)

        third = self.submit(child, "src/third")
        (wt / "src/unfinished").write_text("local edits\n")
        target = {"repo": str(self.repo), "branch": child}
        proof = StopConfirmation(True, pool_instance_id="pool", thread_id="thread", turn_id="turn")
        with (self.pending_turn(third) as job,
              patch.object(self.runtime.runner, "recorded_stop", return_value=proof) as stopped):
            self.tool(opened["lock_header"], "bbx_delegate", {**target, "action": "escalate"})
            frozen = self.delegate("escalate", child, "--reason", "Blocked on third slice")
            stopped.assert_called_once_with(third["request_id"], third["attempt_id"], third["lease_id"],
                                            third["generation"], "pool", "thread", "turn")
            self.assertEqual((frozen["state"], frozen["generation"]), ("ESCALATED", 2))
            self.assertEqual((frozen["frozen_draft_sha"], frozen["dirty_paths"]), (tip, ["src/unfinished"]))
            self.tool(self.lead, "edit_file", {"path": str(self.parent / "src/third")})
            reclaimed = self.submit(TRUNK, "src/third")
        with self.assertRaises(BbxError) as late:
            job.result()
        self.assertEqual(late.exception.code, "DELEGATION_REVOKED")
        child_runs = [row for row in self.cli("status")["runs"] if row["branch"] == child]
        interrupted, = [row for row in child_runs if row["run_id"] == third["run_id"]]
        self.assertEqual(interrupted["state"], "stale")
        self.assertFalse([row for row in child_runs if row["state"] == "active"])
        self.assertEqual(git(wt, "rev-parse", "HEAD").stdout.strip(), tip)
        self.assertEqual(git(self.repo, "rev-parse", "refs/bbx/drafts/" + opened["delegation_id"]).stdout.strip(), tip)
        self.cli("abort", "--branch", TRUNK, "--lease-id", reclaimed["lease_id"])
        for tool, args in (
            ("read_file", {"path": str(wt / "src/api")}), ("edit_file", {"path": str(wt / "src/third")}),
            ("run_command", {"cwd": str(wt), "commandLine": "git status"}), ("send_message", {}),
            ("bbx_wait", {**target, "lease_ids": [third["lease_id"]]}), ("unknown", {}),
        ):
            with self.subTest(tool=tool):
                self.tool(opened["lock_header"], tool, args, "deputy.revoked")
        self.tool(self.lead, "bbx_merge_branch", {**target, "verified_sha": tip}, "host.bbx_role_denied")
        self.cli("merge-branch", child, tip, error="DELEGATION_REVOKED")
        self.submit(child, "src/late", error="DELEGATION_REVOKED")

        # Even a new commit on the revoked worktree cannot replace the frozen draft.
        late_tip = change(wt, "src/unfinished")
        self.delegate("takeover", child, "--draft-sha", late_tip, error="DRAFT_MISMATCH")
        self.assertEqual(self.status(TRUNK)["head_sha"], self.base)
        self.tool(self.lead, "bbx_delegate", {**target, "action": "takeover", "draft_sha": tip})
        taken = self.delegate("takeover", child, "--draft-sha", tip)
        self.assertEqual((taken["state"], taken["takeover_oid"]), ("ESCALATED", tip))
        self.delegate("takeover", child, "--draft-sha", tip, error="DRAFT_MISMATCH")
        files = ["src/first", "src/second"]
        self.assertEqual(git(self.parent, "diff", "--name-only", self.base, "HEAD").stdout.splitlines(), files)
        self.cli("merge-main", TRUNK, tip, error="DELIVERY_REVIEW_REQUIRED")
        scope = self.review(TRUNK, tip)
        fact, = scope["merged_children"]
        self.assertEqual((fact["child_ref"], fact["verified_sha"]), ("refs/heads/" + child, tip))
        self.assertEqual(scope["changed_files"], files)
        self.assertEqual(fact["changed_files"], files)

    def test_2_s2_escalation_during_wait_fences_verified_candidate_before_publication(self):
        opened = self.open_deputy()
        child = opened["child_branch"]
        ticket = self.submit(child, "src/ui")
        with patch.object(self.runtime.runner, "run_turn", side_effect=self.worker):
            self._run_ticket(self.repo, ticket)
        verify = _verify.verify

        def revoke_after_check(*args):
            result = verify(*args)
            self.assertTrue(result.ok, result)
            frozen = self.delegate("escalate", child)
            self.assertIsNone(frozen["frozen_draft_sha"])
            return result

        with patch.object(_verify, "verify", side_effect=revoke_after_check) as check:
            self.cli("wait", "--branch", child, "--lease-ids", ticket["lease_id"], "--timeout-sec", "0",
                     error="DELEGATION_REVOKED")
        check.assert_called_once()
        self.assertEqual(self.status(child)["head_sha"], self.base)
        self.assertFalse((Path(opened["child_wt"]) / "src/ui").exists())

    def test_2_s2_takeover_rechecks_scope_protection_and_read_pins(self):
        for name, path, error in (("outside", "outside", "GIT_FENCE_DENY"),
                                  ("protected", "src/private", "GIT_FENCE_DENY"),
                                  ("pinned", "src/ui", "API_PIN_DRIFT")):
            with self.subTest(case=name):
                opened = self.open_deputy(name=name, pin="src/private")
                child = opened["child_branch"]
                draft = change(Path(opened["child_wt"]), path)
                frozen = self.delegate("escalate", child)
                self.assertEqual(frozen["frozen_draft_sha"], draft)
                before = change(self.parent, "src/private") if name == "pinned" else self.base
                self.delegate("takeover", child, "--draft-sha", draft, error=error)
                self.assertEqual(self.status(TRUNK)["head_sha"], before)

    def test_2_s3_disjoint_parallel_deputies_merge_in_sequence(self):
        first = self.open_deputy(allow="src/ui")
        second = self.open_deputy(name="docs", allow="src/docs", gate="test -s src/docs")
        with ThreadPoolExecutor(2) as pool:
            ui = pool.submit(change, Path(first["child_wt"]), "src/ui")
            docs = pool.submit(change, Path(second["child_wt"]), "src/docs")
            tips = ui.result(), docs.result()

        def merge(opened, tip):
            child = opened["child_branch"]
            self.tool(self.lead, "bbx_merge_branch", {"repo": str(self.repo), "branch": child, "verified_sha": tip})
            merged = self.cli("merge-branch", child, tip)
            status = self.status(TRUNK)
            self.assertEqual(status["head_sha"], merged["main_after"])
            leases = {row["child_branch"]: row for row in status["delegations"]}
            self.assertEqual((leases[child]["state"], leases[child]["merged_oid"]), ("ABSORBED", status["head_sha"]))
            return status["head_sha"], leases

        before, leases = merge(first, tips[0])
        self.assertEqual(before, tips[0])
        self.assertEqual(leases[second["child_branch"]]["state"], "ACTIVE")
        self.cli("review", "--branch", TRUNK, error="OPEN_LEASES")
        after, leases = merge(second, tips[1])
        self.assertEqual(leases[first["child_branch"]]["state"], "ABSORBED")
        self.assertEqual(git(self.parent, "rev-list", "-1", "--parents", "HEAD").stdout.split(), [after, *tips])
        scope = self.review(TRUNK, after)
        self.assertEqual([(row["child_ref"], row["verified_sha"]) for row in scope["merged_children"]],
                         [("refs/heads/" + dep["child_branch"], sha) for dep, sha in zip((first, second), tips)])
        self.assertEqual(scope["changed_files"], ["src/docs", "src/ui"])

    def test_2_s3_parallel_commits_require_green_composite_before_release(self):
        opened = self.open_deputy(gate="test -s src/ui && grep -qx compatible config")
        child, wt = opened["child_branch"], Path(opened["child_wt"])
        with ThreadPoolExecutor(2) as pool:
            parent = pool.submit(change, self.parent, "config", "incompatible\n")
            deputy = pool.submit(change, wt, "src/ui")
            before, tip = parent.result(), deputy.result()
        self.cli("merge-branch", child, tip, error="CHILD_GATE_FAILED")
        status = self.status(TRUNK)
        self.assertEqual((status["head_sha"], status["delegations"][0]["state"]), (before, "ACTIVE"))
        self.assertFalse((self.parent / "src/ui").exists())

        # Neither source tree alone satisfies both checks.
        fixed = change(self.parent, "config", "compatible\n")
        self.tool(self.lead, "bbx_merge_branch", {"repo": str(self.repo), "branch": child, "verified_sha": tip})
        merged = self.cli("merge-branch", child, tip)
        oid = merged["main_after"]
        self.assertEqual(git(self.parent, "rev-list", "-1", "--parents", "HEAD").stdout.split(), [oid, fixed, tip])
        self.assertEqual((self.parent / "config").read_text(), "compatible\n")
        self.assertEqual((self.parent / "src/ui").read_text(), "delivered\n")
        lease, = self.status(TRUNK)["delegations"]
        self.assertEqual((lease["state"], lease["merged_oid"]), ("ABSORBED", oid))
        self.tool(self.lead, "edit_file", {"path": str(self.parent / "src/ui")})
        self.tool(opened["lock_header"], "send_message", {}, "deputy.revoked")
        self.submit(TRUNK, "src/ui")

    def test_2_s3_shared_pool_exit_keeps_unknown_child_exclusive_until_confirmed_abort(self):
        opened = self.open_deputy()
        child = opened["child_branch"]
        parent = self.submit(TRUNK, "config")
        deputy = self.submit(child, "src/ui")
        for ticket, thread in ((parent, "lead"), (deputy, "deputy")):
            self.runtime.occ.bind_lease(self.repo, PoolBinding("shared", thread, "turn", ticket["lease_id"],
                                                              ticket["generation"]))
        lost = TurnResult(False, 75, session_id="lead", turn_id="turn", pool_instance_id="shared", pool_exited=True)
        with patch.object(self.runtime.runner, "run_turn", return_value=lost):
            self._run_ticket(self.repo, parent)
        for ticket in (parent, deputy):
            lease, = self.status(ticket["branch"])["open_leases"]
            self.assertEqual((lease["lease_id"], lease["state"]), (ticket["lease_id"], "UNKNOWN"))

        # Clear the parent job first so only the deputy can block delivery.
        proof = StopConfirmation(True, pool_instance_id="shared", thread_id="lead", turn_id="turn")
        with patch.object(self.runtime.runner, "recorded_stop", return_value=proof):
            self.cli("abort", "--branch", TRUNK, "--lease-id", parent["lease_id"])
        self.assertFalse(self.status(TRUNK)["open_leases"])
        with (patch.object(self.runtime.runner, "recorded_stop", return_value=StopConfirmation(False)),
              patch.object(self.runtime.runner, "interrupt_turn", return_value=StopConfirmation(False)) as interrupt):
            blocked = self.delegate("abort", child, error="OPEN_CHILD_LEASES")
        interrupt.assert_called_once_with(pool_instance_id="shared", thread_id="deputy", turn_id="turn",
                                          lease_id=deputy["lease_id"], generation=deputy["generation"],
                                          request_id=deputy["request_id"], attempt_id=deputy["attempt_id"])
        pending, = blocked["open_child_leases"]
        self.assertEqual((pending["lease_id"], pending["state"]), (deputy["lease_id"], "UNKNOWN"))
        summary, = self.status(TRUNK)["delegations"]
        self.assertEqual((summary["state"], summary["open_child_leases"], summary["unknown_child_leases"]),
                         ("ACTIVE", 1, 1))
        with patch.object(self.runtime.runner, "run_turn") as model:
            self.cli("review", "--branch", TRUNK, error="OPEN_LEASES")
        model.assert_not_called()
        self.cli("merge-branch", child, self.base, error="OPEN_LEASES")
        self.cli("merge-main", TRUNK, self.base, error="OPEN_LEASES")
        self.submit(TRUNK, "src/ui", error="SCOPE_CONFLICT")
        sibling = self.open_deputy(name="docs", allow="docs", gate="test -s docs")
        tip = change(Path(sibling["child_wt"]), "docs")
        self.cli("merge-branch", sibling["child_branch"], tip, error="OPEN_LEASES")
        status = self.status(TRUNK)
        self.assertEqual(status["head_sha"], self.base)
        self.assertEqual({row["child_branch"]: row["state"] for row in status["delegations"]},
                         {child: "ACTIVE", sibling["child_branch"]: "ACTIVE"})
        proof = StopConfirmation(True, pool_instance_id="shared", thread_id="deputy", turn_id="turn")
        with patch.object(self.runtime.runner, "recorded_stop", return_value=proof):
            aborted = self.delegate("abort", child)
        self.assertEqual((aborted["state"], aborted["generation"]), ("ABORTED", 2))
        self.assertFalse(self.status(child)["open_leases"])
        self.cli("merge-branch", sibling["child_branch"], tip)
        self.assertEqual(self.status(TRUNK)["head_sha"], tip)
        self.tool(opened["lock_header"], "read_file", {"path": "src/ui"}, "deputy.revoked")
        self.submit(TRUNK, "src/ui")

    def test_plan_trunk_reviews_shrunk_deputy_and_released_work_then_repairs_incrementally(self):
        trunk, sub = "feat/ui", "feat/ui--sub"
        plan = self.tmp / "plan.md"
        plan.write_text("Integrate the UI and its configuration.\n")
        parent = self.branch(trunk, "--plan", str(plan))
        wt = self.branch(sub, "--base", trunk, gate="test -s src/ui && test -s src/config")
        deputy = self.open_deputy(sub, allow="src/ui,src/config")
        child = deputy["child_branch"]
        shrunk = self.delegate("shrink", child, "--allow", "src/ui")
        self.assertEqual(shrunk["write_scope"], ["src/ui"])
        draft = change(Path(deputy["child_wt"]), "src/ui")
        with patch.object(self.runtime.runner, "run_turn", side_effect=(ALIGNED_ISSUES, ALIGNED_ISSUES, PASS)) as model:
            self.cli("merge-branch", child, draft)
            denied = self._local_bbx(self.runtime, "review", str(self.repo), "--branch", sub, expected_code=2)
            self.assertEqual(denied["code"], "SUBBRANCH_REVIEW_DISALLOWED")
            self.assertEqual(self.status(sub)["review_status"], "UNREVIEWED")
            self.cli("merge-branch", sub, draft, error="CHILD_GATE_FAILED")
            self.assertEqual(self.status(trunk)["head_sha"], self.base)
            tip = change(wt, "src/config")
            merged = self.cli("merge-branch", sub, tip)
            files = ["src/config", "src/ui"]
            self.assertEqual(merged["merged_child"]["changed_files"], files)
            model.assert_not_called()

            prior = self.cli("review", "--branch", trunk)
            prompt = json.loads(model.call_args.args[0].prompt)
            self.assertEqual((prior["review_mode"], prior["reviewed_sha"]), ("trunk_final", tip))
            self.assertEqual(prompt["scope"]["changed_files"], files)
            self.assertEqual(prompt["scope"]["merged_children"], [{
                "child_ref": "refs/heads/" + sub, "verified_sha": tip, "parent_before": self.base,
                "parent_after": tip, "changed_files": files,
            }])
            self.assertEqual(prompt["scope"]["trunk_direct_commit_files"], [])
            for fix in ("first fix", "second fix"):
                tip = change(parent, "src/ui", fix + "\n")
                receipt = self.cli("review", "--branch", trunk)
                prompt = json.loads(model.call_args.args[0].prompt)
                self.assertEqual(receipt["review_mode"], "incremental")
                self.assertEqual(receipt["prior_reviewed_sha"], prior["reviewed_sha"])
                self.assertEqual(prompt["scope"]["diff_range"], f"{prior['reviewed_sha']}..{tip}")
                self.assertEqual(prompt["scope"]["prior_review"], prior["out_path"])
                self.assertEqual(prompt["scope"]["changed_files"], ["src/ui"])
                self.assertEqual(prompt["objective"]["branch_goal"], f"Deliver {trunk}")
                self.assertEqual(prompt["objective"]["plan_role"], "primary")
                prior = receipt
        self.assertEqual(prior["verdict"], "PASS")
        self.assertEqual(self.cli("merge-main", trunk, tip)["verified_sha"], tip)

    def test_plan_subbranch_propagates_deputy_takeover_to_trunk(self):
        sub = "feat/plan--sub"
        wt = self.branch(sub, "--base", TRUNK, gate="test -s config && test -s src/ui")
        before = change(wt, "config")
        empty = self.open_deputy(sub, name="check", gate="test -s config")
        self.cli("merge-branch", empty["child_branch"], before)
        status = self.status(sub)
        self.assertEqual((status["head_sha"], status["review_status"]), (before, "UNREVIEWED"))

        opened = self.open_deputy(sub)
        child = opened["child_branch"]
        tip = change(Path(opened["child_wt"]), "src/ui")
        frozen = self.delegate("escalate", child)
        self.assertEqual(frozen["frozen_draft_sha"], tip)
        taken = self.delegate("takeover", child, "--draft-sha", tip)
        self.assertEqual(taken["takeover_oid"], tip)
        files = ["config", "src/ui"]
        merged = self.cli("merge-branch", sub, tip)
        self.assertEqual(merged["merged_child"]["changed_files"], files)
        self.cli("merge-main", TRUNK, tip, error="DELIVERY_REVIEW_REQUIRED")
        final = self.review(TRUNK, tip)
        self.assertEqual(final["changed_files"], files)
        fact, = final["merged_children"]
        self.assertEqual((fact["child_ref"], fact["verified_sha"], fact["changed_files"]),
                         ("refs/heads/" + sub, tip, files))
