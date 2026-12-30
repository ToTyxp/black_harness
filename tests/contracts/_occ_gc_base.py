"""Shared setup for OCC garbage collection tests."""

from boxes.worktree_occ import WorktreeOccEngine
from tests.contracts._occ_test_base import OccTestBase


class OccGcBase(OccTestBase):
    def setUp(self):
        super().setUp()
        self.engine = WorktreeOccEngine(self.edit_worker)
        self.cache = self.home / ".cache"
