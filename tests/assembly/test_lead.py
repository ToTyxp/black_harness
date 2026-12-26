"""The AGY stream alone never proves delivery."""

from hashlib import sha256
import json
import os
from pathlib import Path
import signal
from unittest.mock import patch
from uuid import uuid4

from tests.assembly._assembly_test_base import RuntimeTestBase
from tests.assembly.fixtures import git


class LeadTests(RuntimeTestBase):
    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "a project"
        self.base = self.init_repo(self.repo)
        self.args = (str(self.repo), "--branch", "feat/topic")
        self.register = ("branch", *self.args, "--goal", "Add a file", "--gate", "true", "--protect", "check.py")
        self.snapshot = self._local_bbx(self.runtime, *self.register, "--coordinator", "codex")
        self.child = Path(self.snapshot["child_wt"])
        (self.child / "new").touch()
        git(self.child, "add", "new")
        git(self.child, "commit", "-m", "New file")
        self.sha = git(self.child, "rev-parse", "HEAD").stdout.strip()
        self.session, self.lead = str(uuid4()), str(uuid4())
        self.report = dict(branch="feat/topic", verified_sha=self.sha, reviewed_sha=self.sha,
                           review_verdict="PASS", intent_aligned=True, base_ref="refs/heads/main", base_sha=self.base)
        self.path = self.tmp / "agy"
        self.enterContext(patch.dict(os.environ, PATH=str(self.tmp) + os.pathsep + os.environ["PATH"]))
        self.fake()

    def fake(self, *, wrong_lock=False, status="SUCCESS"):
        self.path.write_text(f"""#!/usr/bin/env python3
import json, sys
request = json.loads(sys.argv[-1])
def emit(**fields):
    print(json.dumps(fields))
session = {self.session!r}
assert sys.argv[1:5] == ['--agent', 'bbx-relay', '--output-format', 'stream-json']
emit(event="init", conversation_id=session, init=dict(agent="bbx-relay"))
if '--conversation' in sys.argv:
    assert sys.argv[6] == session
    call = dict(tool_name="send_message", tool_info=dict(parameters=dict(Recipient=request['recipient'], Message=request['message'])))
else:
    agent = dict(conversation_id={self.lead!r}, type_name='bbx-squad-lead', initial_prompt={'"other"' if wrong_lock else "request['lock']"})
    call = dict(tool_name="invoke_subagent", subagent_info=dict(subagents=[agent]))
emit(event="step_update", step_update=dict(conversation_id=session, state="DONE", **call))
emit(event="step_update", step_update=dict(conversation_id=session, state="DONE", usage=dict(input_tokens=4)))
emit(event="result", result=dict(conversation_id=session, status={status!r}, response={json.dumps(self.report)!r}))
""", encoding="utf-8")
        self.path.chmod(0o700)

    def dispatch(self, *extra, expected=1):
        return self._local_bbx(self.runtime, "lead", *self.args, "--tier", "flash", *extra, expected_code=expected)

    def test_sigterm_reaps_relay_and_restores_handler(self):
        pidfile = self.tmp / "agy.pid"
        self.path.write_text(f"""#!/usr/bin/env python3
import os, signal, time
from pathlib import Path
Path({str(pidfile)!r}).write_text(str(os.getpid()))
os.kill(os.getppid(), signal.SIGTERM)
time.sleep(10)
""")
        def unexpected_term(signum, frame):
            self.fail("lead did not intercept SIGTERM")

        previous = signal.signal(signal.SIGTERM, unexpected_term)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)
        with self.assertRaises(SystemExit) as stopped:
            self.dispatch()
        self.assertEqual(stopped.exception.code, 128 + signal.SIGTERM)
        self.assertIs(signal.getsignal(signal.SIGTERM), unexpected_term)
        with self.assertRaises(ProcessLookupError):
            os.killpg(int(pidfile.read_text()), 0)

    def test_missing_review_rejects_fabricated_pass_and_binds_one_lead(self):
        self.assertEqual(self.dispatch()["code"], "NEW_REVIEW_REQUIRED")
        self.assertEqual(self.dispatch()["code"], "LEAD_ALREADY_BOUND")
        self.assertEqual(self.dispatch("--conversation", str(uuid4()), "--action", "repair")["code"],
                         "RELAY_SESSION_MISMATCH")
        self.assertEqual(self.dispatch("--conversation", self.session, expected=2)["code"], "INVALID_ARGUMENTS")
        self._local_bbx(self.runtime, *self.register, "--protect", "other.py")
        self.assertEqual(self.dispatch("--conversation", self.session, "--action", "sync")["code"],
                         "RELAY_SESSION_MISMATCH")

    def test_child_delivery_verifies_clean_tip_without_review(self):
        branch = "feat/topic--child"
        self.args = (str(self.repo), "--branch", branch)
        registered = self._local_bbx(self.runtime, "branch", *self.args, "--base", "feat/topic",
                                     "--goal", "Deliver child", "--gate", "test -f new")
        child = Path(registered["child_wt"])
        self.report = dict(branch=branch, verified_sha=self.sha, base_ref="refs/heads/feat/topic", base_sha=self.sha)
        self.fake()
        receipt = self.dispatch(expected=0)
        self.assertEqual(receipt["verified_sha"], self.sha)
        self.assertNotIn("review", receipt)
        resume = ("--conversation", self.session, "--action", "sync")
        (child / "dirty").touch()
        self.assertEqual(self.dispatch(*resume)["code"], "DIRTY_CHILD_WORKTREE")
        (child / "dirty").unlink()
        self.report["verified_sha"] = self.base
        self.fake()
        self.assertEqual(self.dispatch(*resume)["code"], "CHILD_SHA_MISMATCH")
        self.report.update(verified_sha=self.sha, base_ref="refs/heads/main")
        self.fake()
        self.assertEqual(self.dispatch(*resume)["code"], "LEAD_BASE_MISMATCH")

    def test_report_cannot_select_child_rules_for_trunk(self):
        self.report = dict(branch="feat/topic", verified_sha=self.sha, base_ref="refs/heads/feat/other")
        self.fake()
        self.assertEqual(self.dispatch()["code"], "LEAD_NOT_VERIFIED")

    def test_stream_and_fresh_ledger_are_both_required(self):
        dispatch = self.runtime.relay.dispatch

        def run(*args, **kwargs):
            reply = dispatch(*args, **kwargs)
            with self.runtime.occ.open_branch_review(self.repo, "feat/topic") as review:
                self.runtime.occ.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                                      frozen_objective_reviewed=True,
                                                      review_mode="trunk_final")
            return reply

        with patch.object(self.runtime.relay, "dispatch", side_effect=run):
            first = self.dispatch(expected=0)
            self.assertEqual(first["verified_sha"], self.sha)
            self.assertEqual(first["recipient"], self.lead)
            self.assertEqual(first["relay_usage"], {"input_tokens": 4})
            next_turn = self.dispatch("--conversation", self.session, "--action", "sync", expected=0)
            self.assertEqual(next_turn["review"]["round"], 2)
            self.assertEqual(next_turn["recipient"], self.lead)

        with patch("assembly.bbx_cli.confirm_merge", return_value=True):
            self._local_bbx(self.runtime, "merge-main", str(self.repo), "feat/topic", self.sha, "--cleanup")
        self.assertFalse(self.child.exists())
        directory = self.runtime.config_dir / "leads"
        key = sha256(f"{self.repo}\0{self.snapshot['instance_id']}".encode()).hexdigest()
        files = {directory / key, directory / (key + ".lock")}
        self.assertEqual(set(directory.iterdir()), files)
        self.assertEqual(json.loads((directory / key).read_text())["primary_key"], key)

        def collect(*args):
            return self._local_bbx(self.runtime, "gc", str(self.repo), *args)["relay"]["bindings"]

        self.assertEqual(collect("--apply"), [])
        for path in files:
            os.utime(path, (1, 1))
        self.assertEqual(collect(), [key])
        self.assertEqual(set(directory.iterdir()), files)
        self.assertEqual(collect("--apply"), [key])
        self.assertEqual(list(directory.iterdir()), [])

    def test_wrong_lock_rejected_before_session_binding(self):
        self.fake(wrong_lock=True)
        self.assertEqual(self.dispatch()["code"], "INVALID_LEAD_CONTACT")
        self.report["branch"] = "feat/wrong"
        self.fake()
        self.assertEqual(self.dispatch()["code"], "LEAD_BRANCH_MISMATCH")

    def test_failure_and_unavailable_executable(self):
        self.path.unlink()
        with patch.dict(os.environ, PATH="/usr/bin:/bin"):
            self.assertEqual(self.dispatch()["code"], "AGY_UNAVAILABLE")
        self.fake(status="ERROR")
        self.assertEqual(self.dispatch()["code"], "AGY_FAILED")

    def test_unregistered_or_legacy_branch_never_invokes_agy(self):
        self._local_bbx(self.runtime, *self.register, "--reset", "--coordinator", "agy")
        self.assertEqual(self.dispatch()["code"], "CODEX_BRANCH_REQUIRED")
