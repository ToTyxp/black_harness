"""Batch blob reads and read-pin isolation on context failures."""

from dataclasses import replace
import json
import subprocess
import sys
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine, _context_pack, _git, _worker
from contracts.policies.model_policy import get_worker_context_policy
from contracts.ports.worktree_contract import BranchContract
from contracts.primitives.batch_edits import ContextRead
from tests._support.lease import spec
from tests.contracts._occ_context_base import ContextExamBase
from tests.contracts._occ_test_base import commit_paths
from vocab import BbxError


class ContextBatchExam(ContextExamBase):
    def test_batch_blob_reads_share_one_process_and_preserve_mixed_entries(self):
        (self.child / "src/empty.py").write_bytes(b"")
        (self.child / "src/one.py").write_text("alpha\nbeta\n")
        (self.child / "src/two.py").write_text("gamma\ndelta\n")
        (self.child / "src/raw.bin").write_bytes(b"\x00\xff")
        (self.child / "src/link.py").symlink_to("one.py")
        (self.child / "plan.md").write_text("repo plan\n")
        commit_paths(self.child, "Batch context", "src", "plan.md")
        base = _git.head(self.child)
        policy = get_worker_context_policy()
        run = dict(child_wt=str(self.child))

        # Single regular file skips cat-file --batch.
        single = dict(base_sha=base, dynamic_read_pins=[], spec=dict(context_refs=["src/one.py"]))
        with patch.object(_git, "blob_batch", wraps=_git.blob_batch) as batch_spy:
            _context_pack.initial(self.repo, self.repo_state, run, single, policy)
        batch_spy.assert_not_called()

        # Multiple regular blobs share one cat-file --batch across context_refs and repo-relative documents.
        refs = ["src/empty.py", "src/one.py:2-2", "src/two.py", "src/raw.bin", "src/link.py", "src/missing.py"]
        attempt = dict(base_sha=base, dynamic_read_pins=[], spec=dict(
            context_refs=refs, plan=str(self.child / "plan.md")))
        with (patch.object(_git, "blob_batch", wraps=_git.blob_batch) as batch_spy,
              patch.object(_git, "output", wraps=_git.output) as output_spy):
            payload = _context_pack.initial(self.repo, self.repo_state, run, attempt, policy)
        batch_spy.assert_called_once()
        self.assertFalse([c for c in output_spy.call_args_list if "cat-file" in c.args])
        self.assertEqual([row["path"] for row in payload["context"]], ["src/empty.py", "src/one.py", "src/two.py"])
        self.assertEqual(payload["context"][0]["text"], "")
        self.assertEqual(payload["context"][1]["text"], "2: beta\n")
        self.assertEqual(payload["omitted_non_text"], [
            dict(path="src/raw.bin", kind="binary", size=2),
            dict(path="src/link.py", kind="symlink", size=len("one.py")),
        ])
        self.assertEqual(payload["missing_context_refs"], ["src/missing.py"])
        self.assertEqual(payload["documents"]["plan"], "repo plan\n")
        self.assertEqual(
            [pin["path"] for pin in attempt["dynamic_read_pins"]],
            ["src/empty.py", "src/one.py", "src/two.py", "src/raw.bin", "src/link.py", "plan.md"],
        )

        # Multi-file supplement also shares one batch process.
        sup_attempt = dict(base_sha=base, dynamic_read_pins=[])
        reads = (ContextRead("src/one.py", 1, 1), ContextRead("src/two.py", 2, 2))
        with patch.object(_git, "blob_batch", wraps=_git.blob_batch) as sup_spy:
            reply = json.loads(_context_pack.supplement(self.repo, sup_attempt, reads, policy, 1, 0, {}))
        sup_spy.assert_called_once()
        self.assertEqual([b["text"] for b in reply["context"]], ["1: alpha\n", "2: delta\n"])
        self.assertEqual([p["path"] for p in sup_attempt["dynamic_read_pins"]], ["src/one.py", "src/two.py"])

    def _spawn_stub_batch(self, script, *, extra_env=None):
        spawned = []
        real_popen = subprocess.Popen

        def fake_popen(cmd, **kwargs):
            if "cat-file" in cmd and "--batch" in cmd:
                proc = real_popen([sys.executable, "-B", "-c", script], **kwargs)
                spawned.append(proc)
                return proc
            return real_popen(cmd, **kwargs)

        return fake_popen, spawned

    def test_batch_blob_late_nonzero_exit_publishes_zero_pins_and_preserves_git_error(self):
        (self.child / "src/a.py").write_text("aaa\n")
        (self.child / "src/b.py").write_text("bbb\n")
        commit_paths(self.child, "Two blobs", "src/a.py", "src/b.py")
        base = _git.head(self.child)
        oid_a = _git.line(self.child, "rev-parse", "HEAD:src/a.py")
        oid_b = _git.line(self.child, "rev-parse", "HEAD:src/b.py")
        # Deliver both valid payloads cleanly, then exit 23 with stderr diagnostic on EOF.
        stub = (
            "import sys\n"
            f"blobs = {{{oid_a!r}: b'aaa\\n', {oid_b!r}: b'bbb\\n'}}\n"
            "for raw in sys.stdin.buffer:\n"
            "    oid = raw.strip().decode()\n"
            "    data = blobs[oid]\n"
            "    sys.stdout.buffer.write(f'{oid} blob {len(data)}\\n'.encode() + data + b'\\n')\n"
            "    sys.stdout.buffer.flush()\n"
            "sys.stderr.write('fixture: late batch failure\\n')\n"
            "sys.exit(23)\n"
        )
        fake_popen, spawned = self._spawn_stub_batch(stub)
        attempt = dict(base_sha=base, dynamic_read_pins=[], spec=dict(context_refs=["src/a.py", "src/b.py"]))
        with patch.object(subprocess, "Popen", side_effect=fake_popen):
            with self.assertRaises(BbxError) as failure:
                _context_pack.initial(self.repo, self.repo_state, dict(child_wt=str(self.child)),
                                      attempt, get_worker_context_policy())
        self.assertEqual(failure.exception.phase, "git")
        self.assertEqual(failure.exception.code, "GIT_FAILED")
        self.assertEqual(failure.exception.exit_code, 23)
        self.assertIn("fixture: late batch failure", str(failure.exception))
        self.assertEqual(attempt["dynamic_read_pins"], [])
        self.assertEqual(len(spawned), 1)
        self.assertEqual(spawned[0].poll(), 23)
        self.assertTrue(spawned[0].stdin.closed and spawned[0].stdout.closed)

    def test_batch_blob_startup_protocol_and_interrupt_errors_reap_and_publish_no_pins(self):
        (self.child / "src/a.py").write_text("aaa\n")
        (self.child / "src/b.py").write_text("bbb\n")
        commit_paths(self.child, "Two blobs", "src/a.py", "src/b.py")
        base = _git.head(self.child)
        oid_a = _git.line(self.child, "rev-parse", "HEAD:src/a.py")
        policy = get_worker_context_policy()
        run = dict(child_wt=str(self.child))

        # Startup OSError on cat-file --batch (after ls-tree succeeds) preserves git/GIT_FAILED.
        attempt = dict(base_sha=base, dynamic_read_pins=[], spec=dict(context_refs=["src/a.py", "src/b.py"]))
        real_popen = subprocess.Popen
        intercepted = []

        def fail_batch_spawn(cmd, **kwargs):
            if "cat-file" in cmd and "--batch" in cmd:
                intercepted.append(True)
                raise OSError("spawn failed")
            return real_popen(cmd, **kwargs)

        with patch.object(subprocess, "Popen", side_effect=fail_batch_spawn):
            with self.assertRaises(BbxError) as err:
                _context_pack.initial(self.repo, self.repo_state, run, attempt, policy)
        self.assertEqual(intercepted, [True])
        self.assertEqual((err.exception.phase, err.exception.code), ("git", "GIT_FAILED"))
        self.assertEqual(attempt["dynamic_read_pins"], [])

        # Protocol corruptions: bad header, short payload, missing trailing newline.
        cases = (
            ("bad_header", "import sys\nsys.stdin.buffer.readline()\nsys.stdout.buffer.write(b'bogus\\n')\n"),
            ("short_data", f"import sys\nsys.stdin.buffer.readline()\nsys.stdout.buffer.write(b'{oid_a} blob 4\\naa')\n"),
            ("no_newline", f"import sys\nsys.stdin.buffer.readline()\nsys.stdout.buffer.write(b'{oid_a} blob 4\\naaa\\nX')\n"),
        )
        for label, stub in cases:
            with self.subTest(case=label):
                fake_popen, spawned = self._spawn_stub_batch(stub)
                att = dict(base_sha=base, dynamic_read_pins=[], spec=dict(context_refs=["src/a.py", "src/b.py"]))
                with patch.object(subprocess, "Popen", side_effect=fake_popen):
                    with self.assertRaises(BbxError) as err:
                        _context_pack.initial(self.repo, self.repo_state, run, att, policy)
                self.assertEqual((err.exception.phase, err.exception.code), ("git", "GIT_FAILED"))
                self.assertEqual(att["dynamic_read_pins"], [])
                self.assertIsNotNone(spawned[0].poll())
                self.assertTrue(spawned[0].stdin.closed and spawned[0].stdout.closed)

        # KeyboardInterrupt mid-batch propagates, reaps child, closes pipes, publishes zero pins.
        att = dict(base_sha=base, dynamic_read_pins=[], spec=dict(context_refs=["src/a.py", "src/b.py"]))
        spawned_real = []
        real_popen = subprocess.Popen

        def track_popen(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            spawned_real.append(proc)
            return proc

        def interrupt_first(*args, **kwargs):
            raise KeyboardInterrupt

        with (patch.object(subprocess, "Popen", side_effect=track_popen),
              patch.object(_context_pack, "_block", side_effect=interrupt_first)):
            with self.assertRaises(KeyboardInterrupt):
                _context_pack.initial(self.repo, self.repo_state, run, att, policy)
        self.assertEqual(att["dynamic_read_pins"], [])
        self.assertTrue(spawned_real)
        self.assertIsNotNone(spawned_real[-1].poll())
        self.assertTrue(spawned_real[-1].stdin.closed and spawned_real[-1].stdout.closed)

    def test_initial_prompt_budget_overflow_commits_no_new_read_pins(self):
        (self.child / "src/a.py").write_text("a" * 300 + "\n")
        (self.child / "src/b.py").write_text("b" * 300 + "\n")
        commit_paths(self.child, "Budget overflow blobs", "src/a.py", "src/b.py")
        plan = self.root / "plan.md"
        plan.write_text("p" * 800)
        self.engine = WorktreeOccEngine(self.unexpected_worker)
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="Delivery", plan=str(plan)))
        ticket, = self.submit("overflow", dict(spec("one"), context_refs=["src/a.py", "src/b.py"])).tickets
        # Each context item and plan fits individually under 1300 bytes, while the full encoded prompt overflows.
        tight = replace(get_worker_context_policy(), max_initial_bytes=1300)
        with patch.object(_worker, "get_worker_context_policy", return_value=tight):
            result = self.job(ticket.lease_id)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "CONTEXT_ROUNDS_EXCEEDED")
        self.assertEqual(result["dynamic_read_pins"], [])
        persisted = self.repo_state.run(ticket.run_id)["slices"]["one"]["rounds"][0]
        self.assertEqual(persisted["dynamic_read_pins"], [])
