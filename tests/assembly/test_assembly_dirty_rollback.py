"""Exercise installed entry points across both directions of a dirty rollback."""

from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
from uuid import uuid4

from assembly._defaults import STABLE_RELEASES
from assembly.container import build_runtime
from assembly.runtime_hook import handle_pre_tool_use
from boxes.codex_runner._stops import record_stop, record_unstarted
from boxes.codex_runner.home import write_private
from contracts.cli.cli_contract import derive_mcp_timeouts
from contracts.ports.ledger_contract import FactEventInput
from contracts.ports.runner_contract import AttemptIdentity, PoolBinding, TurnResult
from contracts.primitives.runtime_env import resolve_pool_socket_path
from tests._support.lease import crash_before_connect
from tests._support.sandbox import reap_sandbox, sandbox_env
from tests.assembly._assembly_test_base import REPO_ROOT, RuntimeTestBase, review_for_merge
from tests.assembly.fixtures import git, ledger_rows
from tests.contracts._occ_test_base import complete
from vocab import WORKTREE_ROOT_PREFIX


SYNTHETIC_PREFIXES = ("merge_cli_", "merge_sess_", "sess_ptr_", "plan_sess_", "post_error_")


class DirtyRollbackTests(RuntimeTestBase):
    def paths(self, home):
        self.releases = home / ".gemini-codex-runs/releases"
        self.plugins = home / ".gemini/config/plugins"
        self.runtime_dir = self.plugins / "bbx-runtime"
        for directory in (self.releases, self.plugins):
            directory.mkdir(parents=True)

    def publish(self, option, sha, *, reject=False):
        proc = subprocess.run(
            ["bash", str(REPO_ROOT / "scripts/publish-release.sh"), "--releases-dir", str(self.releases),
             "--plugins-dir", str(self.plugins), option, sha],
            cwd=self.tmp, capture_output=True, text=True, timeout=90,
        )
        self.assertEqual(proc.returncode, int(reject), proc.stderr)
        if reject:
            self.assertIn(f"{sha} is not in STABLE_RELEASES", proc.stderr)
        else:
            self.assertEqual((self.releases / "current").resolve(), self.releases / sha)
            self.assertEqual(self.runtime_dir.resolve(), self.releases / sha / "bbx-runtime")
            policy = json.loads((self.runtime_dir / "model-policy.json").read_bytes())
            if sha in STABLE_RELEASES:
                turn = policy["timeouts"]["turn_sec"]
            else:
                turn = max(tier["max_sec"] for tier in policy["effort_turn_timeouts"].values())
            config = json.loads((self.runtime_dir / "mcp_config.json").read_bytes())
            self.assertEqual(config["mcpServers"]["bbx"]["timeoutSeconds"], derive_mcp_timeouts(turn)[1])

    def test_refuse_unlisted_before_git_export(self):
        self.paths(self.home)
        old = self.releases / "existing"
        old.mkdir()
        current = self.releases / "current"
        current.symlink_to(old.name)
        unlisted = "a" * 40
        self.assertNotIn(unlisted, STABLE_RELEASES)
        self.publish("--rollback", unlisted, reject=True)
        self.assertEqual(current.readlink(), Path(old.name))
        self.assertFalse((self.releases / unlisted).exists())

    def cli(self, command, *args, error=False):
        proc = subprocess.run(
            [sys.executable, "-B", str(self.runtime_dir / "bin/bbx"), command, str(self.repo), *args],
            cwd=self.runtime_dir, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(proc.returncode != 0, error, proc.stdout + proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def local(self, *args):
        return self._local_bbx(self.runtime, *args)

    def submit_and_wait(self, branch, name, verify):
        def worker(request, *, request_id=None):
            (Path(request.cwd) / name).write_text("delivered\n")
            return complete(request, name)

        with patch.object(self.runtime.runner, "run_turn", side_effect=worker):
            return self._submit_wait(str(self.repo), "--branch", branch, "--request-id", name, "--allow", name,
                                     "--intent", f"Deliver {name}", "--verify-cmd", verify,
                                     expected_code=int(verify == "false"))

    def interrupted(self, request, *, request_id=None):
        attempt = request.budget.attempt_id
        binding = PoolBinding("pool", "thread", "turn", request.lease_id, request.generation)
        request.on_pool_binding(binding)
        request.confirm_start(attempt)
        record_stop(self.cfg, request_id, attempt, binding)
        return TurnResult(False, 75, reason="pool_unavailable", started_attempt_ids=(attempt,),
                          stop_unconfirmed=True)

    def seed(self):
        branch = "feat/done"
        repo = str(self.repo)
        self.local("branch", repo, "--branch", branch, "--goal", "Deliver done", "--gate", "true")
        sha = self.submit_and_wait(branch, "done", "true")["landed_oid"]
        review_for_merge(self, self.repo, branch, sha)
        merged = self.local("merge-main", repo, branch, sha)
        state = self.repo / ".git/bbx"
        tombstone, = (state / "merges").glob("*.json")
        self.tombstones = {p: p.read_bytes() for p in (tombstone, tombstone.with_suffix(".history"))}
        self.merge_args = dict(repo=str(self.repo), branch=branch, verified_sha=sha)
        self.merge_id = merged["preflight_event_id"]

        self.branch = "feat/open"
        self.local("branch", repo, "--branch", self.branch, "--goal", "Recover work", "--gate", "true")
        failed = self.submit_and_wait(self.branch, "failed", "false")
        self.assertEqual(failed["state"], "ESCALATED")
        self.failed_run = failed["run_id"]
        self.args = ("--branch", self.branch, "--request-id", "lost", "--allow", "lost",
                     "--verify-cmd", "true", "--intent", "Deliver lost")
        with patch("assembly.bbx_cli.launch_jobs") as launch:
            result = self.local("submit", repo, *self.args)
        receipt = launch.call_args.args[-1]
        self.runtime.occ.handoff_camp(self.repo, receipt, job_pid=os.getpid())
        with patch.object(self.runtime.runner, "run_turn", side_effect=self.interrupted):
            self.runtime.occ.run_camp(self.repo, receipt)
        self.ticket, = result["tickets"]
        run = json.loads((state / "runs" / (result["run_id"] + ".json")).read_bytes())
        self.assertGreater(run["camp_pid"], 0)
        self.assertTrue(run["camp_started"])
        item = run["slices"]["s1"]
        self.assertIs(item["host_released"], True)
        lease = item["lease"]
        self.assertEqual(lease["state"], "UNKNOWN")
        keys = ("request_id", "attempt_id", "lease_id", "generation", "pool_instance_id", "thread_id", "turn_id")
        proof = {key: lease[key] for key in keys}
        self.assertTrue(all(proof.values()))
        stops = self.cfg / "turn-stops"
        self.assertIn(proof, [json.loads(p.read_bytes()) for p in stops.glob("*.json")])
        identity = AttemptIdentity("queued", "unused", "withdrawn", 1)
        record_unstarted(self.cfg, identity, lease["pool_instance_id"])
        self.proofs = {p: p.read_bytes() for p in stops.glob("*.json")}
        refund = self.runtime.runner.recorded_stop(identity.request_id, identity.attempt_id, identity.lease_id,
                                                   identity.generation, lease["pool_instance_id"], None, None)
        self.assertTrue(refund.proves_unstarted(identity))
        observer = dict(socket_path=str(resolve_pool_socket_path(self.cfg)), token="test")
        write_private(self.cfg / "pool-observer.json", json.dumps(observer).encode())
        self.assertEqual((self.cfg / "pool-observer.json").stat().st_mode & 0o777, 0o600)

    def test_linked_lead_round_trip(self):
        self._linked_lead_round_trip(case_alias=False)

    def test_linked_lead_case_alias_round_trip(self):
        self._linked_lead_round_trip(case_alias=True)

    def _linked_lead_round_trip(self, *, case_alias):
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("Source export has no Git history")
        self.paths(self.home)
        agy = self.tmp / "agy"
        agy.write_text("""#!/usr/bin/env python3
import json, os, sys
request = json.loads(sys.argv[-1])
session, recipient = os.environ["SESSION"], os.environ["RECIPIENT"]
print(json.dumps(dict(event="init", conversation_id=session, init=dict(agent="bbx-relay"))))
if "--conversation" in sys.argv:
    assert sys.argv[6] == session and request["recipient"] == recipient
    params = dict(Recipient=recipient, Message=request["message"])
    call = dict(tool_name="send_message", tool_info=dict(parameters=params))
else:
    assert request["bbx_relay"] == "start"
    lead = dict(type_name="bbx-squad-lead", initial_prompt=request["lock"], conversation_id=recipient)
    call = dict(tool_name="invoke_subagent", subagent_info=dict(subagents=[lead]))
print(json.dumps(dict(event="step_update", step_update=dict(state="DONE", conversation_id=session, **call))))
result = dict(status="SUCCESS", conversation_id=session, response=json.dumps(dict(error="paused")))
print(json.dumps(dict(event="result", result=result)))
""")
        agy.chmod(0o700)
        os.environ["PATH"] = str(self.tmp) + os.pathsep + os.environ["PATH"]
        for stable in STABLE_RELEASES:
            with self.subTest(stable=stable):
                self.publish("--rollback", stable)
                primary = self.tmp / stable
                self.init_repo(primary)
                for old_first in (True, False):
                    branch = "feat/old" if old_first else "feat/new"
                    snapshot = self.local("branch", str(primary), "--branch", branch, "--goal", "Lead",
                                          "--gate", "true", "--coordinator", "codex")
                    self.repo = Path(snapshot["child_wt"])
                    if case_alias:
                        alternate = self.repo.with_name(self.repo.name.swapcase())
                        if alternate == self.repo or not alternate.exists() or not alternate.samefile(self.repo):
                            self.skipTest("Linked worktree has no case alias")
                        self.repo = alternate
                    args = ("--branch", branch, "--tier", "flash")
                    os.environ["SESSION"], os.environ["RECIPIENT"] = str(uuid4()), str(uuid4())
                    resume = ("--conversation", os.environ["SESSION"], "--action", "sync")

                    def current(repo, *extra):
                        return self._local_bbx(self.runtime, "lead", str(repo), *args, *extra, expected_code=1)["code"]

                    if old_first:
                        self.assertEqual(self.cli("lead", *args, error=True)["code"], "LEAD_BLOCKED")
                        if case_alias:
                            self.assertEqual(current(self.repo), "LEAD_ALREADY_BOUND")
                        else:
                            self.assertEqual(current(primary), "LEAD_ALREADY_BOUND")
                        self.assertEqual(current(self.repo, *resume), "LEAD_BLOCKED")
                        if case_alias:
                            self.assertEqual(current(primary), "LEAD_ALREADY_BOUND")
                    else:
                        self.assertEqual(current(self.repo), "LEAD_BLOCKED")
                    self.assertEqual(self.cli("lead", *args, *resume, error=True)["code"], "LEAD_BLOCKED")
                    self.assertEqual(current(primary, *resume), "LEAD_BLOCKED")
                    self.repo = primary
                    self.assertEqual(self.cli("lead", *args, *resume, error=True)["code"], "LEAD_BLOCKED")

    def test_archived_state_preserves_tickets_and_literal_deputy_scope_through_gc(self):
        self.repo = self.tmp / "project"
        self.init_repo(self.repo)
        repo, branch = str(self.repo), "feat/archive"
        state = self.repo / ".git/bbx"
        state.mkdir()
        workspace = "Moved_repo-123456"
        identity = state / "workspace_id"
        identity.write_text(workspace + "\n")
        parent = self.local("branch", repo, "--branch", branch, "--goal", "Deliver UI", "--gate", "true")
        self.assertIn(WORKTREE_ROOT_PREFIX + workspace, Path(parent["child_wt"]).parts)
        args = ("--branch", branch, "--request-id", "Repeat", "--allow", "docs/**",
                "--verify-cmd", "true", "--intent", "Write docs")
        with patch("assembly.bbx_cli.launch_jobs"):
            submitted = self.local("submit", repo, *args)
        ticket, = submitted["tickets"]
        self.local("abort", repo, "--branch", branch, "--lease-id", ticket["lease_id"])
        deputy = self.local("delegate", repo, "--action", "open", "--branch", branch, "--deputy-id", "ui",
                            "--allow", "app/**", "--goal", "Localize UI", "--gate", "true")

        run_id = submitted["run_id"]
        hot_run = state / "runs" / f"{run_id}.json"
        hot_lease = state / "delegations" / (deputy["delegation_id"] + ".json")
        run = state / "archive/runs" / hot_run.name
        lease = state / "archive/delegations" / hot_lease.name
        request = state / "requests" / (sha256(b"Repeat").hexdigest() + ".json")
        locks = (state / "locks/runs/ab/gone.lock", state / "locks/slices/cd/gone__s1.lock")
        for path in (run, lease, request, *locks):
            path.parent.mkdir(parents=True)
        hot_run.rename(run)
        hot_lease.rename(lease)
        request.write_text(json.dumps(json.loads(run.read_bytes())["request"]))
        scope = "app/[locale]/**"
        lease.write_text(json.dumps({**json.loads(lease.read_bytes()), "write_scope": [scope]}))
        for path in locks:
            path.touch()
        evidence = {p: p.read_bytes() for p in (identity, run, lease, request)}

        archived = self.local("status", repo, run_id)["run"]
        self.assertEqual(archived["slices"][ticket["slice_id"]]["lease"]["state"], "ABORTED")
        replay = self.local("submit", repo, *args)
        self.assertTrue(replay["replayed"])
        self.assertEqual((replay["run_id"], replay["tickets"]), (run_id, [ticket]))
        conflict = self._local_bbx(self.runtime, "submit", repo, *args[:-1], "Changed", expected_code=1)
        self.assertEqual(conflict["code"], "REQUEST_CONFLICT")
        child = Path(deputy["child_wt"])
        binding = self.runtime.occ.resolve_child_worktree(self.repo, deputy["child_branch"])
        self.assertTrue(binding.registered)
        self.assertEqual((binding.child_wt, binding.allowed_scope), (child, (scope,)))
        for segment, expected in (("[locale]", "allow"), ("l", "deny")):
            target = child / "app" / segment / "page.tsx"
            payload = dict(workspace=repo, cwd=repo, lastUserInput=deputy["lock_header"],
                           toolCall=dict(name="edit_file", args=dict(TargetFile=str(target))))
            verdict = handle_pre_tool_use(json.dumps(payload), self.runtime)
            self.assertEqual(verdict["decision"], expected, verdict)
            if expected == "deny":
                self.assertIn("deputy.outside_allow", verdict["reason"])

        lead = f'[SUBAGENT_LOCK role=squad_lead branch={branch} repo="{repo}"]'
        target = Path(parent["child_wt"]) / "app/[locale]/page.tsx"
        payload = dict(workspace=repo, cwd=repo, lastUserInput=lead,
                       toolCall=dict(name="edit_file", args=dict(TargetFile=str(target))))
        verdict = handle_pre_tool_use(json.dumps(payload), self.runtime)
        self.assertEqual(verdict["decision"], "deny", verdict)
        self.assertIn("host.branch_protect", verdict["reason"])

        dry = self.local("gc", repo)
        self.assertFalse(dry["warnings"])
        self.assertTrue(set(map(str, locks)) <= {row["path"] for row in dry["locks"] if row["reclaimable"]})
        self.assertTrue(all(path.exists() for path in locks))
        applied = self.local("gc", repo, "--apply")
        self.assertFalse(applied["warnings"])
        self.assertTrue(set(map(str, locks)) <= set(applied["removed_locks"]))
        self.assertFalse(any(path.exists() for path in (*locks, hot_run, hot_lease)))
        self.assertTrue(child.is_dir())
        self.assertEqual({p: p.read_bytes() for p in evidence}, evidence)

    def test_stable_round_trip(self):
        self.assertTrue(STABLE_RELEASES)
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("Source export has no Git history")
        head = git(REPO_ROOT, "rev-parse", "HEAD").stdout.strip()
        for stable in STABLE_RELEASES:
            with self.subTest(stable=stable):
                root = self.tmp / stable
                root.mkdir()
                with patch.dict(os.environ, sandbox_env(root), clear=True):
                    self.paths(root / "home")
                    self.cfg, self.logs = root / "cfg", root / "logs"
                    self.runtime = build_runtime(config_dir=self.cfg, log_dir=self.logs)
                    self.repo = root / "repo"
                    self.init_repo(self.repo)
                    try:
                        self.round_trip(head, stable)
                    finally:
                        reap_sandbox(root)

    def round_trip(self, head, stable):
        self.publish("--target-sha", head)
        self.seed()
        self.transcript = self.repo.parent / "transcript.jsonl"
        self.response(0)
        self.hooks()
        self.check_keys(1)
        self.check_key_only_replay()
        sha = self.merge_args["verified_sha"]
        self.merge_hook("lower-first", sha)
        self.check_keys(1, sessions=2)
        events = self.logs / "events"
        before = {p: p.read_bytes() for p in events.glob(".*.jsonl.keys-v2")}
        self.assertTrue(before)
        self.assertFalse((self.releases / stable).exists())
        self.publish("--rollback", stable)
        self.recover()
        self.response(1)
        rows = ledger_rows(self.logs)
        self.hooks()
        self.merge_hook("lower-first", sha)
        self.assertEqual(len(ledger_rows(self.logs)), len(rows) + 1)
        self.check_keys(2, sessions=2)
        self.check_index(events, "keys-v1", "ids")
        self.merge_hook("stable-first", sha.upper())
        self.check_merge_sessions(sha)
        for path, data in before.items():
            self.assertEqual(path.read_bytes(), data)

        legacy = crash_before_connect(self.runtime_dir, self.repo, self.branch, self.cfg, self.logs)
        stale = self.releases / ("b" * 40)
        stale.mkdir()
        self.publish("--target-sha", head)
        snapshots = {p.name for p in self.releases.iterdir() if p.is_dir() and not p.is_symlink()}
        self.assertEqual(snapshots, {head, stable})
        rows = ledger_rows(self.logs)
        self.hooks()
        for session in ("stable-first", "lower-first"):
            self.merge_hook(session, sha.upper())
            self.merge_hook(session, sha)
        self.assertEqual(ledger_rows(self.logs), rows)
        self.check_merge_sessions(sha)
        self.check_keys(2, sessions=3)
        self.check_index(events, "keys-v2", "keys")
        self.check_legacy_authorization(legacy)
        self.collect()

    def check_key_only_replay(self):
        # Model a writer that has retired the aliases, in a separate journal without sidecars.
        logs = self.repo.parent / "key-only"
        daily = logs / "events/2001-01-01.jsonl"
        daily.parent.mkdir(parents=True)
        rows = ledger_rows(self.logs)
        aliases = {}
        for row in rows:
            if row.get("preflight_event_id", "").startswith(SYNTHETIC_PREFIXES):
                ref = row.pop("preflight_event_id")
                key = ref[:-12] + ref[-12:].lower() if ref.startswith("merge_sess_") else ref
                self.assertEqual(row["idempotency_key"], key)
                aliases[ref] = row
        self.assertEqual(len(aliases), len(SYNTHETIC_PREFIXES))
        daily.write_text("".join(json.dumps(row) + "\n" for row in rows))
        ledger = build_runtime(config_dir=self.cfg, log_dir=logs).ledger
        for ref, row in aliases.items():
            with self.subTest(ref=ref):
                self.assertTrue(ledger.has_preflight_event(ref))
                event = FactEventInput(row["component"], row["action"], 0, preflight_event_id=ref)
                self.assertEqual(ledger.append_event(event), row["event_id"])
        with patch.dict(os.environ, BBX_LOG_DIR=str(logs)):
            replay = self.cli("merge-main", self.merge_args["branch"], self.merge_args["verified_sha"])
            self.assertEqual(replay["preflight_event_id"], self.merge_id)
            self.hooks()
        self.assertEqual(ledger_rows(logs), rows)

    def check_legacy_authorization(self, ticket):
        path = self.repo / ".git/bbx/runs" / (ticket["run_id"] + ".json")
        item = json.loads(path.read_bytes())["slices"][ticket["slice_id"]]
        attempt, = item["rounds"]
        self.assertNotIn("runner_authority", attempt)
        self.assertEqual(attempt["attempt_states"], {ticket["attempt_id"]: "authorized"})
        self.assertIsNone(item["lease"]["pool_instance_id"])
        stopped = self.cli("abort", "--branch", self.branch, "--lease-id", ticket["lease_id"], error=True)
        self.assertEqual(stopped["state"], "UNKNOWN")
        parked = json.loads(path.read_bytes())["slices"][ticket["slice_id"]]
        self.assertEqual(parked["attempts_used"], 1)
        self.assertEqual(parked["rounds"][-1]["attempt_states"], attempt["attempt_states"])
        self.assertEqual({p: p.read_bytes() for p in (self.cfg / "turn-stops").glob("*.json")}, self.proofs)

    def check_index(self, events, suffix, domain):
        for daily in events.glob("*.jsonl"):
            sidecar = events / f".{daily.name}.{suffix}"
            checksum, payload = sidecar.read_bytes().split(b"\n", 1)
            self.assertEqual(checksum.decode(), sha256(payload).hexdigest())
            index = json.loads(payload)
            self.assertEqual(index["offset"], daily.stat().st_size)
            for row in map(json.loads, daily.read_bytes().splitlines()):
                if "idempotency_key" in row:
                    self.assertEqual(index[domain][row["idempotency_key"]], row["event_id"])

    def recover(self):
        status = self.cli("status")
        self.assertEqual(status["total_runs"], 3)
        self.assertEqual(status["merges"][0]["verified_sha"], self.merge_args["verified_sha"])
        leases = {row["lease_id"]: row["state"] for branch in status["branches"] for row in branch["open_leases"]}
        lease_id = self.ticket["lease_id"]
        self.assertEqual(leases[lease_id], "UNKNOWN")
        failed = self.cli("status", self.failed_run)["run"]
        self.assertEqual(failed["slices"]["s1"]["lease"]["state"], "ESCALATED")
        aborted = self.cli("abort", "--branch", self.branch, "--lease-id", lease_id)
        self.assertEqual(aborted["state"], "ABORTED")
        replay = self.cli("submit", *self.args)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["tickets"], [self.ticket])
        conflict = self.cli("submit", *self.args[:-1], "Different intent", error=True)
        self.assertEqual(conflict["code"], "REQUEST_CONFLICT")

    def response(self, step):
        with self.transcript.open("a", encoding="utf-8") as stream:
            print(json.dumps(dict(type="PLANNER_RESPONSE", step_index=step, created_at="2026-12-15T01:15:07Z")),
                  file=stream)

    def hook(self, event, conversation="rollback-test", **fields):
        payload = dict(conversationId=conversation, cwd=str(self.repo), workspace=str(self.repo),
                       transcriptPath=str(self.transcript), artifactDirectoryPath=str(self.repo.parent), **fields)
        proc = subprocess.run(
            [sys.executable, "-B", str(self.runtime_dir / "runtime/runtime_hook.py"), "--event", event],
            input=json.dumps(payload), text=True, capture_output=True, timeout=15, cwd=self.runtime_dir,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def merge_hook(self, conversation, sha):
        args = dict(self.merge_args, verified_sha=sha)
        self.hook("PostToolUse", conversation, toolCall=dict(name="bbx-runtime_bbx_bbx_merge_main", args=args))

    def hooks(self):
        self.hook("Stop", lastUserInput="/plan")
        self.merge_hook("rollback-test", self.merge_args["verified_sha"].upper())
        error = dict(ok=False, truncated=True, exit_code=19, preflight_event_id=self.merge_id)
        self.hook("PostToolUse", toolCall=dict(name="bbx-runtime_bbx_bbx_exec", args=dict(repo=str(self.repo))),
                  toolResult=dict(isError=True, content=[dict(type="text", text=json.dumps(error))]))

    def check_merge_sessions(self, sha):
        refs = [row["preflight_event_id"] for row in ledger_rows(self.logs)
                if row.get("preflight_event_id", "").startswith("merge_sess_")]
        self.assertCountEqual(refs, [f"merge_sess_rollback-test_{sha[:12].upper()}",
                                     f"merge_sess_lower-first_{sha[:12]}",
                                     f"merge_sess_stable-first_{sha[:12].upper()}"])

    def check_keys(self, count, sessions=1):
        rows = ledger_rows(self.logs)
        refs = [r["preflight_event_id"] for r in rows if "preflight_event_id" in r]
        for prefix in SYNTHETIC_PREFIXES:
            expected = sessions if prefix in ("merge_sess_", "sess_ptr_") else 1
            self.assertEqual(sum(ref.startswith(prefix) for ref in refs), expected, prefix)
        keys = [r["idempotency_key"] for r in rows if "idempotency_key" in r]
        for phase in ("reserve", "finish"):
            self.assertEqual(keys.count(f"{self.ticket['attempt_id']}:{phase}"), 1)
        responses = [r["idempotency_key"] for r in rows if r["action"] == "agy_response"]
        self.assertEqual(len(responses), count)
        self.assertEqual(len(set(responses)), count)

    def collect(self):
        ref = "refs/bbx/rollback/orphan"
        git(self.repo, "update-ref", ref, "HEAD")
        dry = self.cli("gc")
        self.assertIn(ref, [r["ref"] for r in dry["refs"] if r["reclaimable"]])
        git(self.repo, "show-ref", "--verify", ref)
        self.assertIn(ref, self.cli("gc", "--apply")["removed_refs"])
        self.assertEqual(git(self.repo, "show-ref", "--verify", "--quiet", ref, check=False).returncode, 1)
        for path, data in (self.proofs | self.tombstones).items():
            self.assertEqual(path.read_bytes(), data)
