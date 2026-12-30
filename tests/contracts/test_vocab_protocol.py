"""Stable on-disk names and process protocol values."""

import unittest

import vocab
from contracts.ports import worktree_contract
from vocab import protocol


class ProtocolTests(unittest.TestCase):
    def test_public_values(self):
        expected = {
            "COLD_ARCHIVE_RETENTION_SEC": 14 * 86400,
            "JJ_LOCKS_SUBDIR": "jj-locks",
            "GATE_SLOTS_SUBDIR": "gate-slots",
            "TURN_TIMEOUT_EXIT_CODE": 124,
            "TEMP_FAILURE_EXIT_CODE": 75,
            "APPROVAL_POLICY_FILENAME": "approval_policy.json",
            "WORKER_CWD_DIR": ".worker-cwd",
            "POLICY_LOCK_FILE": ".policy.lock",
            "RUN_LOCKS_SUBDIR": "runs",
            "SLICE_LOCKS_SUBDIR": "slices",
            "LEASES_SUBDIR": "leases",
            "JJ_SUBDIR": "jj",
            "JOBS_SUBDIR": "jobs",
            "REQUESTS_SUBDIR": "requests",
            "MERGES_SUBDIR": "merges",
            "INSTANCES_SUBDIR": "instances",
            "DELEGATIONS_SUBDIR": "delegations",
            "DELEGATION_BRANCHES_SUBDIR": "delegation_branches",
            "DELEGATION_WORKTREES_DIR": "delegations",
        }
        for module in (vocab, protocol):
            self.assertFalse(hasattr(module, "MIN_JJ_VERSION"))
        for name, value in expected.items():
            with self.subTest(name=name):
                self.assertEqual(getattr(protocol, name), value)
                self.assertIn(name, vocab.__all__)
                self.assertIs(getattr(vocab, name), getattr(protocol, name))

    def test_workspace_layout(self):
        self.assertEqual(protocol.WORKSPACE_ID_FILE, "workspace_id")
        self.assertEqual(protocol.WORKSPACE_BINDING_FILE, ".bbx-workspace.json")
        self.assertEqual(protocol.ARCHIVE_SUBDIR, "archive")

    def test_worktree_exports(self):
        for name in ("POLICY_LOCK_FILE", "RUN_LOCKS_SUBDIR", "SLICE_LOCKS_SUBDIR", "LEASES_SUBDIR",
                     "JOBS_SUBDIR", "REQUESTS_SUBDIR", "DELEGATION_WORKTREES_DIR"):
            self.assertIs(getattr(worktree_contract, name), getattr(protocol, name))
