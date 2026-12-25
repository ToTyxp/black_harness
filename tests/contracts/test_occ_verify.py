"""Managed checkout retention and local gate cleanup."""

from boxes.worktree_occ import WorktreeOccEngine
from tests.contracts._occ_test_base import DEFAULT_VERIFY_CMD, OccTestBase


class CowExam(OccTestBase):
    def test_unconfirmed_checkout_survives_exit_and_inner_gate_cleans_up(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        with engine.create_cow_sandbox(self.repo) as handle:
            root = handle.checkout.parent.parent
            self.assertTrue(engine.verify_checkout(handle.checkout, DEFAULT_VERIFY_CMD).ok)
            self.assertEqual(list(root.iterdir()), [handle.checkout.parent])
        self.assertTrue(handle.checkout.is_dir())
        handle.mark_stopped()
        self.assertFalse(handle.checkout.parent.exists())
