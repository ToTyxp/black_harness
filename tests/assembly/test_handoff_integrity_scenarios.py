"""End-to-end handoff evidence across branch, worker, transport and release boundaries."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import create_autospec, patch

from assembly import bbx_job_host, runtime_hook
from boxes import agy_relay
from boxes.codex_runner.transport import LOCK
from boxes.worktree_occ import _delivery, _git
from contracts.cli.cli_contract import CLI_CONTRACT_VERSION, MCP_OUTPUT_LIMIT_BYTES, encode_cli_receipt
from contracts.ports.lead_contract import SQUAD_AGENT
from contracts.ports.ledger_contract import FactEventInput
from contracts.ports.runner_contract import CodexRunnerPort, PoolLiveSnapshot, StopConfirmation
from contracts.ports.worktree_contract import (
    LeaseTicket, ObserverDelegation, ObserverMerge, ObserverRun, ObserverWorktreeStatus, TicketBinding, WorktreeOccPort,
)
from scripts.checks import check_handoff_contracts
from tests.assembly import test_bbx_mcp
from tests.assembly._assembly_test_base import REPO_ROOT, RuntimeTestBase, release_snapshot
from tests.assembly.fixtures import git, ledger_rows, mcp_session
from tests.assembly.test_assembly_branch_review import ISSUES, PASS
from tests.assembly.test_wave_a_plan_tree_review2 import LEFT, RIGHT, TRUNK, change
from tests.contracts import test_codex_protocol_schema
from tests.contracts._occ_test_base import complete
from vocab import BbxError


ASSUMPTION = "文档由另一支负责"


class _HandoffBase(RuntimeTestBase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), BBX_CONFIG_DIR=str(self.cfg_dir),
                                     BBX_LOG_DIR=str(self.log_dir)))
        self.repo = self.tmp / "project"
        self.base = self.init_repo(self.repo)
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        self.plan = self.tmp / "plan.md"
        self.plan.write_text("Deliver feature.txt and docs.md.\n")

    def cli(self, command, *args, expected_code=0):
        return self._local_bbx(self.runtime, command, str(self.repo), *args, expected_code=expected_code)

    def branch(self, name=TRUNK, *, plan=None, gate="true"):
        options = [] if name == TRUNK else ["--base", TRUNK]
        if plan:
            options.extend(["--plan", str(plan)])
        receipt = self.cli("branch", "--branch", name, "--goal", f"Deliver {name}", "--gate", gate, *options)
        return Path(receipt["child_wt"])

    def review(self, mode, *, report=PASS):
        with patch.object(self.runtime.runner, "run_turn", return_value=report) as run:
            receipt = self.cli("review", "--branch", TRUNK)
        run.assert_called_once()
        turn = run.call_args.args[0]
        prompt = json.loads(turn.prompt)
        self.assertEqual((turn.role, receipt["review_mode"], prompt["review_mode"]), ("review", mode, mode))
        self.assertEqual(receipt["reviewed_sha"], prompt["head_sha"])
        self.assertEqual(receipt["verdict"], json.loads(report.raw_text)["verdict"])
        return prompt

    def trunk_status(self):
        trunk, = [row for row in self.cli("status")["branches"] if row["branch"] == TRUNK]
        return trunk["review_status"]


class TrunkReviewScenarios(_HandoffBase):
    def test_hi_s1_unclaimed_parent_plan_output_blocks_delivery_after_two_child_merges(self):
        self.plan.write_text("Deliver feature.txt, tests.txt and docs.md.\n")
        change(self.repo, "Makefile", "check:\n\t@test -s feature.txt && test -s tests.txt\n")
        trunk = self.branch(plan=self.plan, gate="make check")
        left = change(self.branch(LEFT), "feature.txt")
        right = change(self.branch(RIGHT), "tests.txt")
        self.cli("merge-branch", LEFT, left)
        tip = self.cli("merge-branch", RIGHT, right)["main_after"]
        self.assertFalse((trunk / "docs.md").exists())
        missing_docs = replace(ISSUES, raw_text=ISSUES.raw_text.replace("feature.txt", "docs.md"))
        prompt = self.review("trunk_final", report=missing_docs)
        self.assertEqual(prompt["objective"]["plan"], str(self.plan))
        self.assertEqual(prompt["objective"]["plan_role"], "primary")
        scope = prompt["scope"]
        self.assertEqual(scope["trunk_direct_commit_files"], [])
        self.assertEqual(prompt["head_sha"], tip)
        self.assertCountEqual(scope["changed_files"], ["feature.txt", "tests.txt"])
        self.assertEqual(
            [(c["child_ref"], c["verified_sha"], c["changed_files"]) for c in scope["merged_children"]],
            [("refs/heads/" + LEFT, left, ["feature.txt"]), ("refs/heads/" + RIGHT, right, ["tests.txt"])],
        )
        denied = self.cli("merge-main", TRUNK, tip, expected_code=1)
        self.assertEqual(denied["code"], "DELIVERY_REVIEW_REQUIRED")

        tip = change(trunk, "docs.md")
        fixed = self.review("incremental")
        self.assertEqual(fixed["scope"]["changed_files"], ["docs.md"])
        upstream = change(self.repo, "upstream.txt")
        git(trunk, "merge", "--no-edit", "main")
        refresh = self.review("incremental")
        self.assertTrue(refresh["preflight_checks"]["gate_verified"]["full_suite_verified"])
        self.assertEqual((refresh["scope"]["prior_reviewed_sha"], refresh["main_base_sha"]), (tip, upstream))
        self.assertEqual(self.trunk_status(), "FRESH")

    def test_hi_s1_historical_seam_and_derived_delta_require_trunk_final(self):
        self.assert_invalid_trunk_history("trunk_seam")
        prompt = self.review("trunk_final")
        self.assertEqual(prompt["objective"]["plan"], str(self.plan))
        self.assertEqual(self.trunk_status(), "FRESH")
        merged = self.cli("merge-main", TRUNK, prompt["head_sha"])
        self.assertEqual(merged["main_after"], prompt["head_sha"])

    def test_hi_s1_historical_aggregate_and_derived_delta_cannot_authorize_merge(self):
        self.assert_invalid_trunk_history("gate_only_skip")

    def test_hi_s1_missing_mode_and_derived_delta_cannot_authorize_merge(self):
        self.assert_invalid_trunk_history(None)

    def assert_invalid_trunk_history(self, initial_mode):
        trunk = self.branch(plan=self.plan)
        tip = change(self.branch(LEFT), "feature.txt")
        self.cli("merge-branch", LEFT, tip)
        occ = self.runtime.occ
        # Archive the historical records without asking today's router to issue them.
        for mode in (initial_mode, "incremental"):
            with self.subTest(mode=mode):
                prior = None
                if mode == "incremental":
                    prior = tip
                    tip = change(trunk, "docs.md")
                with occ.open_branch_review(self.repo, TRUNK) as facts:
                    record = occ.commit_branch_review(
                        self.repo, facts, json.loads(PASS.raw_text), review_mode=mode,
                        gate_only_refresh=mode == "gate_only_skip", frozen_objective_reviewed=True,
                        prior_reviewed_sha=facts.prior_reviewed_sha, plan_sha256=facts.plan_sha256,
                    )
                self.assertEqual((record.verdict, record.reviewed_sha, record.merged_child_count), ("PASS", tip, 1))
                self.assertEqual((record.review_mode, record.prior_reviewed_sha), (mode, prior))
                self.assertIs(record.frozen_objective_reviewed, True)
                self.assertEqual(self.trunk_status(), "UNREVIEWED")
                denied = self.cli("merge-main", TRUNK, tip, expected_code=1)
                self.assertEqual(denied["code"], "DELIVERY_REVIEW_REQUIRED")
                self.assertEqual(git(self.repo, "rev-parse", "HEAD").stdout.strip(), self.base)


class ChildReviewScenarios(_HandoffBase):
    def test_hi_s1_delta_crosses_first_child_at_new_tip(self):
        before = change(self.branch(plan=self.plan), "docs.md")
        self.review("trunk_final")
        tip = change(self.branch(LEFT), "feature.txt")
        self.cli("merge-branch", LEFT, tip)
        self.assertNotEqual(before, tip)
        self.assert_invalid_delta_chain(tip, (0, 1, 1))

    def test_hi_s1_delta_crosses_second_child_at_same_tip(self):
        self.branch(plan=self.plan)
        tip = change(self.branch(LEFT), "feature.txt")
        git(self.branch(RIGHT), "merge", "--ff-only", tip)
        self.cli("merge-branch", LEFT, tip)
        self.review("trunk_final")
        merged = self.cli("merge-branch", RIGHT, tip)
        self.assertEqual((merged["main_before"], merged["main_after"]), (tip, tip))
        self.assert_invalid_delta_chain(tip, (1, 2, 2))

    def test_hi_s1_delta_inherits_modeless_intermediate_refresh(self):
        self.branch(plan=self.plan)
        tip = change(self.branch(LEFT), "feature.txt")
        self.cli("merge-branch", LEFT, tip)
        self.review("trunk_final")
        self.assert_invalid_delta_chain(tip, (1, 1, 1), modeless=True)

    def assert_invalid_delta_chain(self, tip, counts, *, modeless=False):
        occ = self.runtime.occ
        for mode in ("gate_only_skip" if modeless else "incremental", "incremental"):
            with occ.open_branch_review(self.repo, TRUNK) as facts:
                occ.commit_branch_review(
                    self.repo, facts, json.loads(PASS.raw_text), review_mode=mode,
                    gate_only_refresh=mode == "gate_only_skip", frozen_objective_reviewed=True,
                    prior_reviewed_sha=facts.prior_reviewed_sha, plan_sha256=facts.plan_sha256,
                )
        if modeless:
            # Current writers require a mode on refresh. Remove only that historical field.
            snapshot = occ.active_branch(self.repo, TRUNK)
            root, middle, delta = snapshot.reviews
            _delivery.save_branch_snapshot(_git.repository(self.repo)[1], replace(
                snapshot, reviews=(root, replace(middle, review_mode=None), delta),
            ))
        with occ.open_branch_review(self.repo, TRUNK) as facts:
            root, middle, delta = facts.reviews
            self.assertEqual(tuple(r.merged_child_count for r in facts.reviews), counts)
            self.assertEqual((middle.prior_reviewed_sha, delta.prior_reviewed_sha), (root.reviewed_sha, tip))
            self.assertEqual(middle.review_mode, None if modeless else "incremental")
            self.assertIs(middle.gate_only_refresh, modeless)
        self.assertEqual(self.trunk_status(), "UNREVIEWED")
        denied = self.cli("merge-main", TRUNK, tip, expected_code=1)
        self.assertEqual(denied["code"], "DELIVERY_REVIEW_REQUIRED")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").stdout.strip(), self.base)
        scope = self.review("trunk_final")["scope"]
        self.assertEqual(len(scope["merged_children"]), counts[-1])
        self.assertEqual(scope["merged_children"][-1]["parent_after"], tip)
        self.assertEqual(self.trunk_status(), "FRESH")

    def test_hi_s2_same_tip_child_invalidates_incremental_until_full_review(self):
        trunk = self.branch()
        change(trunk, "contract.txt")
        self.review("trunk_final")
        tip = change(self.branch(LEFT), "feature.txt")
        git(self.branch(RIGHT), "merge", "--ff-only", tip)
        self.cli("merge-branch", LEFT, tip)
        first = self.review("trunk_final")["scope"]
        self.assertEqual(first["trunk_direct_commit_files"], ["contract.txt"])
        self.assertEqual(len(first["merged_children"]), 1)
        self.assertEqual(self.review("incremental")["head_sha"], tip)
        self.assertEqual(self.trunk_status(), "FRESH")

        merged = self.cli("merge-branch", RIGHT, tip)
        self.assertEqual((merged["main_before"], merged["main_after"]), (tip, tip))
        self.assertEqual(self.trunk_status(), "UNREVIEWED")
        denied = self.cli("merge-main", TRUNK, tip, expected_code=1)
        self.assertEqual(denied["code"], "DELIVERY_REVIEW_REQUIRED")
        scope = self.review("trunk_final")["scope"]
        self.assertEqual([(c["child_ref"], c["parent_after"]) for c in scope["merged_children"]],
                         [("refs/heads/" + LEFT, tip), ("refs/heads/" + RIGHT, tip)])
        delta = self.review("incremental")["scope"]
        self.assertEqual(delta["prior_reviewed_sha"], tip)
        self.assertEqual(delta["diff_range"], f"{tip}..{tip}")
        self.assertEqual(delta["changed_files"], [])


class WorkerAndTransportScenarios(_HandoffBase):
    @staticmethod
    def feature_worker(request, *, request_id=None):
        (Path(request.cwd) / "feature.txt").write_text("done\n")
        return complete(request, "feature.txt")

    def run_launched_job(self, host, branch, submitted):
        ticket, = submitted["tickets"]
        self.assertEqual(submitted["run_id"], ticket["run_id"])
        host.Popen.assert_called_once()
        with patch.object(bbx_job_host, "build_runtime", return_value=self.runtime):
            self.assertEqual(bbx_job_host.main(host.Popen.call_args.args[0][3:]), 0)
        waited = self.cli("wait", "--branch", branch, "--lease-ids", ticket["lease_id"], "--timeout-sec", "0")
        self.assertEqual((waited["state"], waited["lease_id"], waited["run_id"]),
                         ("ABSORBED", ticket["lease_id"], ticket["run_id"]))
        return waited

    def test_hi_s3_worker_keeps_frozen_child_objective_without_child_review(self):
        self.branch()
        for suffix, plan, intent in (("goal", None, None), ("both", self.plan, None),
                                     ("slice", self.plan, "Write feature.txt")):
            with self.subTest(suffix=suffix):
                branch = f"{TRUNK}--{suffix}"
                self.branch(branch, plan=plan)

                options = ["--intent", intent] if intent else []
                with (patch.object(bbx_job_host, "subprocess", DEVNULL=subprocess.DEVNULL) as host,
                      patch.object(self.runtime.runner, "run_turn", side_effect=self.feature_worker) as run):
                    submitted = self.cli(
                        "submit", "--branch", branch, "--request-id", suffix,
                        "--allow", "feature.txt", "--verify-cmd", "test -s feature.txt", *options,
                    )
                    waited = self.run_launched_job(host, branch, submitted)
                run.assert_called_once()
                self.assertEqual(run.call_args.kwargs["request_id"], suffix)
                turn = run.call_args.args[0]
                self.assertEqual(turn.role, "worker")
                self.assertTrue(turn.graph_dir)
                payload = json.loads(turn.prompt)
                self.assertEqual(payload.get("intent"), intent)
                self.assertNotIn("goal", payload)
                self.assertEqual(payload["branch_goal"], f"Deliver {branch}")
                self.assertEqual(payload.get("plan"), str(plan) if plan else None)
                self.assertEqual(payload.get("plan_role"), "background_only" if plan else None)
                self.assertEqual(git(self.repo, "rev-parse", branch).stdout.strip(), waited["landed_oid"])
                with patch.object(self.runtime.runner, "run_turn") as reviewer:
                    denied = self.cli("review", "--branch", branch, expected_code=2)
                reviewer.assert_not_called()
                self.assertEqual(denied["code"], "SUBBRANCH_REVIEW_DISALLOWED")

    def test_hi_s4_readonly_lease_index_preserves_ticket_replay_and_claim_diagnostic(self):
        self.branch()
        index = self.repo / ".git/bbx/leases"
        index.mkdir(exist_ok=True)
        index.chmod(0o555)
        self.addCleanup(index.chmod, 0o700)
        args = ("submit", "--branch", TRUNK, "--request-id", "same", "--allow", "feature.txt", "--verify-cmd", "true")
        failure = BbxError("job", "STALE_GENERATION", str(self.repo), details={"private": "worker input"})

        def claim(command, *, stderr, **kwargs):
            with redirect_stderr(stderr):
                self.assertNotEqual(bbx_job_host.main(command[3:]), 0)

        # Intercept only the detached launch. Git and registration still use real subprocesses.
        with (patch.object(bbx_job_host, "subprocess", wraps=subprocess) as host,
              patch.object(bbx_job_host, "build_runtime", return_value=self.runtime),
              patch.object(self.runtime.occ, "run_job", side_effect=failure) as job):
            host.Popen.side_effect = claim
            for replayed in (False, True):
                receipt = self.cli(*args)
                self.assertTrue(receipt["ok"])
                self.assertIs(receipt["replayed"], replayed)
                self.assertEqual(receipt["lease_index_warning"], "PermissionError")
                host.Popen.assert_called_once()
                event = ledger_rows(self.log_dir)[-1]
                self.assertEqual(event["event_id"], receipt["preflight_event_id"])
                self.assertEqual((event["action"], event["anomaly_type"]), ("submit", "LEASE_INDEX_WARNING"))
                self.assertEqual(event["local_only"]["raw_diag"], receipt["lease_index_warning"])
                if not replayed:
                    raw_ticket, = receipt["tickets"]
                    ticket = LeaseTicket(**{**raw_ticket, "binding": TicketBinding(**raw_ticket["binding"])})
                    self.assertEqual((ticket.state, ticket.request_id, ticket.run_id),
                                     ("ACTIVE", "same", receipt["run_id"]))
                    self.assertEqual(ticket.binding.lease_id, ticket.lease_id)
                    self.assertEqual(ticket.binding.attempt_id, ticket.attempt_id)
                    saved = json.loads((index.parent / "runs" / (receipt["run_id"] + ".json")).read_bytes())
                self.assertEqual(receipt["tickets"], saved["request"]["receipt"]["tickets"])
        job.assert_called_once_with(self.repo, lease_id=ticket.lease_id, generation=ticket.generation)
        diagnostic = json.loads((self.log_dir / "job-host.stderr.log").read_bytes())
        self.assertEqual(diagnostic, {"code": failure.code, "lease_id": ticket.lease_id})
        self.assertEqual(list(index.iterdir()), [])

    def test_hi_s4_readonly_job_host_log_preserves_single_dispatch_and_absorption(self):
        self.branch()
        log = self.log_dir / "job-host.stderr.log"
        log.touch()
        log.chmod(0o444)
        self.addCleanup(log.chmod, 0o600)
        args = ("submit", "--branch", TRUNK, "--request-id", "once", "--allow", "feature.txt", "--verify-cmd", "true")

        with (patch.object(bbx_job_host, "subprocess", DEVNULL=subprocess.DEVNULL) as host,
              patch.object(self.runtime.runner, "run_turn", side_effect=self.feature_worker) as run):
            first = self.cli(*args)
            self.assertTrue(first["ok"])
            self.assertIs(first["replayed"], False)
            ticket, = first["tickets"]
            self.assertEqual(ticket["state"], "ACTIVE")
            self.assertEqual(first["job_host_diag_warning"], "JOB_HOST_DIAG_UNAVAILABLE")
            host.Popen.assert_called_once()
            self.assertEqual(host.Popen.call_args.kwargs["stderr"], subprocess.DEVNULL)
            event = ledger_rows(self.log_dir)[-1]
            self.assertEqual(event["event_id"], first["preflight_event_id"])
            self.assertEqual((event["action"], event["is_anomaly"], event["exit_code"]), ("submit", True, 0))
            self.assertEqual(event["local_only"]["raw_diag"], first["job_host_diag_warning"])
            replay = self.cli(*args)
            self.assertTrue(replay["ok"])
            self.assertIs(replay["replayed"], True)
            self.assertEqual(replay["tickets"], first["tickets"])
            self.run_launched_job(host, TRUNK, first)
            run.assert_called_once()
            host.Popen.assert_called_once()
        self.assertEqual(log.read_bytes(), b"")

    def test_hi_s5_stdio_rejects_upgrade_and_rollback_until_reconnect(self):
        self.assertEqual(CLI_CONTRACT_VERSION, "13.0")
        old_bridge = self.tmp / "bridge_12_0.py"
        old_bridge.write_text(
            "import runpy, sys\n"
            f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
            "from contracts.cli import cli_contract\n"
            "cli_contract.CLI_CONTRACT_VERSION = '12.0'\n"
            "runpy.run_module('assembly.bbx_mcp', run_name='__main__')\n"
        )
        for entry, bridge, runtime in ((old_bridge, "12.0", "13.0"), (test_bbx_mcp.BRIDGE, "13.0", "12.0")):
            with self.subTest(bridge=bridge, runtime=runtime):
                binary = test_bbx_mcp.StdioMcpTests.fake_runtime(self.tmp / runtime, "b", version=runtime)
                env = {**os.environ, "BBX_TEST_MARKERS": str(self.tmp), "BBX_RUNTIME_BIN": str(binary)}
                with mcp_session(entry, env) as session:
                    session.call("bbx_submit", repo=str(self.repo), branch=TRUNK, request_id="once")
                    result = session.receive()["result"]
                self.assertTrue(result["isError"])
                message = result["content"][0]["text"]
                self.assertIn(f"contract version changed (bridge {bridge}, runtime {runtime})", message)
                self.assertIn("Reconnect MCP", message)

    def test_hi_s5_real_diff_caps_whitespace_samples_in_receipt_and_prompt(self):
        change(self.branch(), "feature.txt", "line  \n" * 26_000)
        with patch.object(self.runtime.runner, "run_turn", return_value=PASS) as run:
            receipt = self.cli("review", "--branch", TRUNK)
        prompt = json.loads(run.call_args.args[0].prompt)
        diff = receipt["preflight_checks"]["diff_check"]
        self.assertEqual(prompt["preflight_checks"]["diff_check"], diff)
        self.assertEqual(diff["whitespace_warning_count"], 26_000)
        self.assertIs(diff["whitespace_warnings_truncated"], True)
        self.assertEqual([line.split(": ")[0] for line in diff["whitespace_warnings"]],
                         [f"feature.txt:{i}" for i in range(1, 51)])

    def test_hi_s5_oversized_stdio_receipts_keep_evidence_and_fail_closed_on_overflow(self):
        binary = test_bbx_mcp.StdioMcpTests.fake_runtime(self.tmp / "releases", "b")
        env = {**os.environ, "BBX_TEST_MARKERS": str(self.tmp), "BBX_RUNTIME_BIN": str(binary)}
        branch = {"branch": TRUNK}
        request_id = "retry-" + "x" * (8 * 1024)
        submit = {**branch, "request_id": request_id}
        tip, landing = "a" * 40, "b" * 40
        identities = [{"lease_id": f"l{i}", "run_id": "r", "slice_id": f"s{i}", "generation": 1, "state": "ACTIVE"}
                      for i in range(100)]
        cases = [
            ("review", branch, {"verdict": "ISSUES_FOUND", "intent_aligned": False, "review_mode": "trunk_final",
                                "repo_head_sha": tip, "reviewed_sha": tip, "out_path": "/report", "round": 2}),
            ("submit", submit, {"tickets": identities, "lease_index_warning": "PermissionError",
                                "job_host_diag_warning": "JOB_HOST_DIAG_UNAVAILABLE",
                                "request_id": request_id, "replayed": True}),
            ("merge_branch", {**branch, "verified_sha": tip},
             {"verified_sha": tip, "main_after": landing, "parent_after": landing}),
            ("exec", {"prompt_text": "inspect"}, {"head_drifted": True, "repo_head_sha": tip, "out": "/output"}),
            ("wait", branch, {"state": "ABSORBED", "landed_oid": landing, "request_id": request_id}),
        ]
        with mcp_session(test_bbx_mcp.BRIDGE, env) as session:
            def transmit(command, args, receipt, *, incomplete):
                self.assertGreater(len(json.dumps(receipt)), 1 << 20)
                frame = encode_cli_receipt(receipt, "mcp")
                self.assertLessEqual(len(frame), 1 << 20)
                (self.tmp / "receipt.json").write_bytes(frame)
                session.call("bbx_" + command, repo=str(self.repo), **args)
                result = session.receive()["result"]
                body = result["content"][0]["text"]
                self.assertLessEqual(len(body.encode()), 1 << 20)
                data = json.loads(body)
                self.assertIs(data["truncated"], True)
                self.assertIs(result["isError"], incomplete)
                self.assertIs(data["ok"], not incomplete)
                self.assertIs(data.get("evidence_incomplete", False), incomplete)
                return data

            for command, args, fields in cases:
                with self.subTest(command=command):
                    expected = {**fields, "instance_id": "instance", "contract_version": CLI_CONTRACT_VERSION}
                    receipt = {"ok": True, "details": {"verdict": "PASS", "text": "x" * (1 << 20)}, **expected}
                    if command == "merge_branch":
                        receipt["merged_child"] = {"parent_after": landing, "merge_parents": [self.base, tip]}
                    data = transmit(command, args, receipt, incomplete=command == "review")
                    if command == "review":
                        self.assertEqual(data["out_path"], fields["out_path"])
                        self.assertEqual(data["verdict"], fields["verdict"])
                    else:
                        self.assertEqual({key: data[key] for key in expected}, expected)

            oversized = {"ok": True, "request_id": request_id, "future_control": "x" * (1 << 20)}
            data = transmit("submit", submit, oversized, incomplete=True)
            self.assertEqual(data["request_id"], request_id)
            self.assertNotIn("future_control", data)


class ObserverAndReleaseScenarios(_HandoffBase):
    def sidecar(self, snapshot, workspace):
        core = snapshot / "bbx-observer/sidecars/bbx_observer/core.mjs"
        binary = snapshot / "bbx-runtime/bin/bbx"
        script = """
import { channel } from 'node:diagnostics_channel';
const children = [];
channel('child_process').subscribe(({ process }) => children.push(process));
const { handleStatus, handlePoolLive } = await import(process.argv[1]);
const status = await handleStatus({ workspaceUri: process.argv[2] });
const live = await handlePoolLive();
console.log(JSON.stringify([status, live, children.map(child => child.spawnargs)]));
"""
        status, live, calls = json.loads(subprocess.check_output(
            ["node", "--input-type=module", "-e", script, core.as_uri(), workspace.as_uri()],
            env={**os.environ, "BBX_RUNTIME_BIN": str(binary)}, cwd=self.tmp, text=True, timeout=15,
        ))
        self.assertEqual(calls, [[str(binary), "status", str(workspace), "--observer"],
                                 [str(binary), "status", "--pool"]])
        expected = self._local_bbx(self.runtime, "status", str(workspace), "--observer")
        self.assertIs(expected.pop("ok"), True)
        self.assertEqual(expected.pop("contract_version"), CLI_CONTRACT_VERSION)
        self.assertEqual(status, {"ok": True, "status": expected})
        return status["status"], live

    def event(self, workspace):
        return self.runtime.ledger.append_event(FactEventInput(
            "bbx_cli", "probe", 0, repo=str(workspace), workspace=str(workspace), raw_diag=str(self.plan),
        ))

    def test_hi_s6_observer_preserves_events_and_reports_only_git_error_code(self):
        event = self.event(self.repo)
        (self.repo / ".git/config").write_text("[private-config\n")
        status = self.cli("status", "--observer")
        self.assertEqual(status["repo_error"], "GIT_FAILED")
        self.assertEqual((status["runs"], status["merges"], status["leases"]), ([], [], []))
        self.assertEqual([row["event_id"] for row in status["events"]], [event])
        self.assertNotIn("private-config", json.dumps(status))

        linked = self.tmp / "symlink"
        linked.mkdir()
        (linked / ".git").symlink_to(self.repo / ".git")
        status = self._local_bbx(self.runtime, "status", str(linked), "--observer")
        self.assertEqual(status["repo_error"], "GIT_METADATA_SYMLINK")

    def test_hi_s6_observer_serializes_nested_readonly_projections(self):
        run = ObserverRun("run", "Deliver", 0, 1, "run_active", "2026-01-01")
        with patch.object(self.runtime.occ, "observer_status", return_value=ObserverWorktreeStatus(runs=(run,))):
            status = self.cli("status", "--observer")
        self.assertEqual(status["runs"], [asdict(run)])

    def test_observer_rejects_oversized_rows_without_emitting_partial_data(self):
        goal = "界" * (MCP_OUTPUT_LIMIT_BYTES // 3 + 1)
        scope = ("src/" + "a" * 100,) * 10000
        delegation = ObserverDelegation("d", 1, "feat/a", "feat/b", "ACTIVE", scope, None, None, None, 0, 0)
        for snapshot in (
            ObserverWorktreeStatus(runs=(ObserverRun("r", goal, 0, 1, "run_active", "2026-01-01"),)),
            ObserverWorktreeStatus(merges=(ObserverMerge("2026-01-01", run_ids=("r" * 100,) * 11000),)),
            ObserverWorktreeStatus(delegations=(delegation,)),
        ):
            with patch.object(self.runtime.occ, "observer_status", return_value=snapshot):
                failure = self.cli("status", "--observer", expected_code=1)
            self.assertIs(failure["ok"], False)
            self.assertIs(failure["evidence_incomplete"], True)
            self.assertEqual(failure["code"], "OBSERVER_OUTPUT_LIMIT_EXCEEDED")
            self.assertTrue({"runs", "merges", "delegations"}.isdisjoint(failure))
            self.assertLessEqual(len(encode_cli_receipt(failure)), MCP_OUTPUT_LIMIT_BYTES)

    def test_hi_s6_observer_matches_both_worktrees_and_isolates_bad_records(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        linked = self.tmp / "linked"
        git(self.repo, "worktree", "add", "--detach", str(linked))
        unrelated = self.event(plain)
        events = [self.event(self.repo), self.event(linked)]
        observer = self._local_bbx(self.runtime, "status", str(plain), "--observer")
        self.assertEqual(observer["repo_error"], "")
        self.assertEqual((observer["runs"], observer["merges"], observer["leases"]), ([], [], []))
        self.assertEqual([row["event_id"] for row in observer["events"]], [unrelated])

        state = self.repo / ".git/bbx"
        runs, merges = state / "runs", state / "merges"
        for directory in (runs, merges):
            directory.mkdir(parents=True)
            (directory / "bad.json").write_text("{")
        secret = {"plan": str(self.plan), "protect": ["private/**"]}
        for name in ("one", "two"):
            (runs / f"{name}.json").write_text(json.dumps({
                "run_id": name, "branch_contract": secret, "slices": {"s1": {"spec": secret}},
            }))
        (merges / "valid.json").write_text(json.dumps({"main_after": self.base, **secret}))
        daily, = (self.log_dir / "events").glob("*.jsonl")
        with daily.open("a") as stream:
            stream.write("broken\n")
        status = self._local_bbx(self.runtime, "status", str(linked), "--observer")
        self.assertCountEqual([row["event_id"] for row in status["events"]], events)
        self.assertCountEqual([row["run_id"] for row in status["runs"]], ["one", "two"])
        self.assertEqual([row["main_after"] for row in status["merges"]], [self.base])
        self.assertEqual((status["corrupt_runs"], status["corrupt_merges"], status["corrupt_events"]), (1, 1, 1))
        for private in (str(self.plan), "private/**", '"protect"'):
            self.assertNotIn(private, json.dumps(status))
        for extra in (("--probe",), ("--stats",), ("--pool",), ("one",), ("one", "s1")):
            with self.subTest(extra=extra):
                self.cli("status", *extra, "--observer", expected_code=2)

    def test_pool_exposes_only_public_turn_fields_and_reachability(self):
        snapshot = PoolLiveSnapshot(
            running=True, pid=123, snapshot_root="/private", error="secret", active_turns=1,
            live_turns=({"session_id": "session", "step_count": 3, "lease_id": "private",
                         "pool_instance_id": "private", "last_tool_kind": {"secret": True}},),
        )
        with patch.object(self.runtime.runner, "read_pool_live_status", return_value=snapshot):
            pool = self._local_bbx(self.runtime, "status", "--pool")["pool"]
        public = json.loads(json.dumps(asdict(snapshot.to_public())))
        self.assertEqual(pool, {**public, "reachable": True})
        self.assertEqual(pool["live_turns"][0]["step_count"], 3)
        self.assertNotIn("private", json.dumps(pool))
        self.assertNotIn("secret", json.dumps(pool))

    def test_hi_s6_locked_pool_without_socket_is_unreachable_in_cli_and_sidecar(self):
        snapshot = self.enterContext(release_snapshot())
        lock = self.cfg_dir / LOCK
        lock.touch(mode=0o600)
        with lock.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            pool = self._local_bbx(self.runtime, "status", "--pool")["pool"]
            self.assertEqual((pool["running"], pool["reachable"]), (False, False))
            self.assertNotIn("error", pool)
            _, live = self.sidecar(snapshot, self.repo)
            self.assertEqual(live, {"ok": False, "error": "POOL_UNREACHABLE"})
        self.assertTrue(self._local_bbx(self.runtime, "status", "--pool")["pool"]["reachable"])

    def hook(self, event, payload):
        with redirect_stdout(StringIO()) as output:
            code = runtime_hook.main(["--event", event], stdin_text=json.dumps(payload), container=self.runtime)
        self.assertEqual(code, 0, output.getvalue())
        return output.getvalue()

    def test_hi_s7_reordered_relay_and_multiline_squad_response(self):
        self.branch()
        lock = f"[SUBAGENT_LOCK role=squad_lead branch={TRUNK} repo={self.repo}]"
        request = "  " + json.dumps({"tier": "inherit", "bbx_relay": "start", "lock": lock}, indent=2)
        payload = {"cwd": str(self.repo), "workspace": str(self.repo), "lastUserInput": request}
        launch = {"name": "invoke_subagent", "args": {"TypeName": SQUAD_AGENT, "Prompt": lock}}
        decision = json.loads(self.hook("PreToolUse", {**payload, "toolCall": launch}))
        self.assertEqual(decision["decision"], "allow", decision)
        other = {"name": "run_command", "args": {"commandLine": "pwd"}}
        denied = json.loads(self.hook("PreToolUse", {**payload, "toolCall": other}))
        self.assertEqual(denied["decision"], "deny")
        self.assertIn("guard:host.relay_denied", denied["reason"])

        report = {"state": "completed", "verified_sha": self.base, "assumptions": [ASSUMPTION]}
        response = 'Checking gate\n{"progress": 1}\n  ' + json.dumps(report, indent=2).replace("\n", "\n  ")
        self.assertEqual(json.loads(agy_relay._report(response)), report)

    def test_hi_s7_broken_review_and_unreadable_transcript_leave_structured_warnings(self):
        payload = {"toolCall": {"name": "bbx_review", "args": {"repo": str(self.repo), "branch": TRUNK}},
                   "toolResult": 'progress\n{"verdict":'}
        self.assertEqual(self.hook("PostToolUse", payload), "")
        transcript = self.tmp / "transcript.jsonl"
        transcript.write_bytes(b'{"type":"PLANNER_RESPONSE",\xff\n')
        transcript.chmod(0)
        self.addCleanup(transcript.chmod, 0o600)
        stop = {"conversationId": "session", "transcriptPath": str(transcript), "workspace": str(self.repo)}
        self.assertEqual(self.hook("Stop", stop), "")
        review, warning = ledger_rows(self.log_dir)
        for row, action in ((review, "post_tool_bbx"), (warning, "stop_check")):
            self.assertEqual((row["action"], row["is_anomaly"], row["anomaly_type"]), (action, True, "TOOL_EXEC_ERROR"))
            self.assertNotEqual(row["exit_code"], 0)
        self.assertIn("review", review["local_only"]["raw_diag"])
        self.assertIn("agy_meter", warning["local_only"]["raw_diag"])

    def test_hi_s7_stop_counts_only_complete_corrupt_lines_and_keeps_planner_usage(self):
        transcript = self.tmp / "transcript.jsonl"
        planner = {"type": "PLANNER_RESPONSE", "created_at": "2026-12-14T01:19:37Z"}
        transcript.write_text("\n".join([
            json.dumps({**planner, "step_index": 1, "input_tokens": 101}),
            '{"type":broken}',
            'not JSON',
            json.dumps({**planner, "step_index": 2, "input_tokens": 57}),
            '{"type":',
        ]))
        stop = {"conversationId": "session", "transcriptPath": str(transcript), "workspace": str(self.repo)}
        self.assertEqual(self.hook("Stop", stop), "")
        first, second, warning = ledger_rows(self.log_dir)
        for row, step, tokens in ((first, 1, 101), (second, 2, 57)):
            self.assertEqual((row["provider"], row["action"], row["exit_code"]), ("agy", "agy_response", 0))
            self.assertEqual(row["idempotency_key"], f"agy:session:{planner['created_at']}:{step}")
            self.assertEqual(row["metrics"]["input_tokens"], tokens)
        self.assertEqual((warning["action"], warning["is_anomaly"], warning["anomaly_type"]),
                         ("stop_check", True, "TOOL_EXEC_ERROR"))
        self.assertNotEqual(warning["exit_code"], 0)
        self.assertEqual(warning["local_only"]["raw_diag"], "agy_meter corrupt_records=2")

    def test_hi_s8_strict_ports_carry_stop_job_and_review_identity(self):
        tip = change(self.branch(), "feature.txt")
        runner = create_autospec(CodexRunnerPort, instance=True, spec_set=True)
        occ = create_autospec(WorktreeOccPort, instance=True, spec_set=True)
        review = replace(self.runtime.review, occ=occ, runner=runner)
        runtime = replace(self.runtime, runner=runner, occ=occ, review=review)
        binding = dict(pool_instance_id="pool", request_id="request", attempt_id="attempt",
                       lease_id="lease", generation=2, thread_id="thread", turn_id="turn")
        runner.recorded_stop.return_value = StopConfirmation(False)
        runner.interrupt_turn.return_value = StopConfirmation(True)
        self.assertTrue(runtime.confirm_stopped(binding).confirmed)
        runner.recorded_stop.assert_called_once_with("request", "attempt", "lease", 2, "pool", "thread", "turn")
        runner.interrupt_turn.assert_called_once_with(**binding)
        with patch.object(bbx_job_host, "build_runtime", return_value=runtime):
            self.assertEqual(bbx_job_host.main([str(self.repo), "lease", "2"]), 0)
        occ.run_job.assert_called_once_with(self.repo, lease_id="lease", generation=2)

        occ.open_branch_review.side_effect = self.runtime.occ.open_branch_review
        occ.verify_checkout.side_effect = self.runtime.occ.verify_checkout
        occ.commit_branch_review.side_effect = self.runtime.occ.commit_branch_review
        runner.run_turn.return_value = PASS
        receipt = self._local_bbx(runtime, "review", str(self.repo), "--branch", TRUNK)
        self.assertEqual((receipt["verdict"], receipt["reviewed_sha"]), ("PASS", tip))
        runner.run_turn.assert_called_once()
        occ.commit_branch_review.assert_called_once()

    def test_hi_s8_codex_requests_notifications_and_responses_match_both_exports(self):
        # Use the same live app-server schema exports and wire exchange as the contract exam.
        test_codex_protocol_schema.CodexProtocolSchemaTest("test_protocol").debug()

    def test_hi_s8_handoff_fence_accepts_repository_and_identifies_four_violations(self):
        # Time the first scan in a fresh interpreter, excluding interpreter startup.
        script = """
import json
from time import perf_counter, process_time
from scripts.checks.check_handoff_contracts import ROOT, scan_repository

wall_start = perf_counter()
cpu_start = process_time()
findings = scan_repository(ROOT)
cpu_elapsed = process_time() - cpu_start
wall_elapsed = perf_counter() - wall_start
print(json.dumps([cpu_elapsed, wall_elapsed, [str(issue) for issue in findings]]))
"""
        cpu_elapsed, wall_elapsed, findings = json.loads(subprocess.check_output(
            [sys.executable, "-B", "-c", script], cwd=REPO_ROOT, timeout=15,
        ))
        self.assertEqual(findings, [])
        self.assertLess(cpu_elapsed, 0.080)
        # Parallel make check contention inflates wall time even when CPU stays well under 80ms.
        self.assertLess(wall_elapsed, 1.000)

        root = self.tmp / "negative"
        for directory in ("contracts/ports", "assembly", "boxes/sample", "boxes/observer_ui"):
            (root / directory).mkdir(parents=True)
        (root / "contracts/ports/sample_contract.py").write_text(
            "@dataclass(frozen=True)\nclass ReadReceipt:\n    ok: bool\n"
            "class SamplePort(Protocol):\n    def read(self) -> ReadReceipt: ...\n"
        )
        (root / "boxes/sample/service.py").write_text("class SampleEngine:\n    def read(self): pass\n")
        (root / "assembly/container.py").write_text(
            "class RuntimeContainer:\n    service: SampleEngine\n"
            "def run(rt: RuntimeContainer):\n    rt.service.undeclared()\n"
        )
        (root / "assembly/read.py").write_text("open('.git/bbx/runs/sample.json')\n")
        (root / "assembly/receipt.py").write_text(
            "def read(rt: RuntimeContainer):\n    return rt.service.read().get('ok')\n"
        )
        (root / "boxes/observer_ui/private.py").touch()
        findings = check_handoff_contracts.scan_repository(root)
        expected = {
            "assembly/container.py": "SamplePort.undeclared",
            "assembly/read.py": "worktree_occ",
            "assembly/receipt.py": "typed receipt ReadReceipt",
            "boxes/observer_ui/private.py": "zero Python",
        }
        self.assertCountEqual([issue.file for issue in findings], expected)
        for issue in findings:
            self.assertIn(expected[issue.file], issue.invariant)

    def test_hi_s9_isolated_release_sidecar_and_candidate_review_turns(self):
        # Always build from this source tree, including when the suite shares a prebuilt release.
        snapshot = self.enterContext(release_snapshot())
        observer = snapshot / "bbx-observer"
        self.assertEqual(list(observer.rglob("*.py")), [])
        runtime = snapshot / "bbx-runtime"
        template = snapshot / "bbx-conductor/prompts/CODE_REVIEW_PROMPT.md"
        for path in (snapshot, runtime / "bin/bbx", observer / "sidecars/bbx_observer/core.mjs", template):
            self.assertFalse(path.stat().st_mode & 0o222, path)
        event = self.event(self.repo)
        status, live = self.sidecar(snapshot, self.repo)
        self.assertEqual([row["event_id"] for row in status["events"]], [event])
        self.assertTrue(live["ok"], live)
        self.assertIs(live["pool"]["running"], False)

        # The interpreter has no checkout on sys.path. Capture the actual TurnRequest at the model boundary.
        script = """
import json, sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path.cwd()))
from assembly.container import build_runtime
from contracts.ports.review_contract import ReviewRequest
from contracts.ports.runner_contract import TurnResult

rt = build_runtime()
with patch.object(rt.runner, "run_turn", return_value=TurnResult(True, 0, raw_text=sys.stdin.read())) as run:
    result = rt.review.run_review(ReviewRequest(Path(sys.argv[1]), sys.argv[2]))
run.assert_called_once()
request = run.call_args.args[0]
print(json.dumps([result.exit_code, json.loads(request.prompt), request.multi_agent, request.instructions]))
"""
        for branches in (((LEFT, "left.txt"),), ((LEFT, "left.txt"), (RIGHT, "right.txt"))):
            with self.subTest(children=len(branches)):
                self.repo = self.tmp / f"tree-{len(branches)}"
                self.init_repo(self.repo)
                self.branch()
                tips = [(branch, change(self.branch(branch), name)) for branch, name in branches]
                for branch, tip in tips:
                    self.cli("merge-branch", branch, tip)
                raw = subprocess.check_output(
                    [sys.executable, "-I", "-B", "-c", script, str(self.repo), TRUNK],
                    cwd=runtime, env={**os.environ, "TMPDIR": str(self.tmp)},
                    input=PASS.raw_text, text=True, timeout=30,
                )
                code, prompt, multi_agent, instructions = json.loads(raw)
                self.assertEqual((code, prompt["review_mode"]), (0, "trunk_final"))
                self.assertCountEqual(prompt["scope"]["changed_files"], [name for _, name in branches])
                children = prompt["scope"]["merged_children"]
                self.assertEqual([(c["child_ref"], c["verified_sha"]) for c in children],
                                 [("refs/heads/" + branch, tip) for branch, tip in tips])
                self.assertIs(prompt["multi_agent"], len(branches) == 2)
                self.assertIs(multi_agent, prompt["multi_agent"])
                self.assertEqual(instructions, template.read_text())
                for clause in ("multi_agent == true", "Map-Reduce", "merged_children", "trunk_direct_commit_files",
                               "只读", "跨盒接缝", "无人认领", "终裁"):
                    self.assertIn(clause, instructions)
