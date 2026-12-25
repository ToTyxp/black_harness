"""Cancellation margins derived from the model policy."""

from math import ceil
from unittest import TestCase

from contracts.cli.cli_contract import MCP_CHILD_TERM_GRACE_SEC, MCP_SHUTDOWN_GRACE_SEC
from contracts.policies.model_policy import DETACH_TIMEOUT_SEC, STALLED_DETACH_TIMEOUT_SEC


class McpDeadlineTests(TestCase):
    def test_shutdown_allows_child_to_finish_detach(self):
        self.assertEqual((DETACH_TIMEOUT_SEC, STALLED_DETACH_TIMEOUT_SEC), (5.0, 30.0))
        self.assertEqual(MCP_CHILD_TERM_GRACE_SEC, DETACH_TIMEOUT_SEC + 4.0)
        self.assertEqual(MCP_SHUTDOWN_GRACE_SEC, ceil(MCP_CHILD_TERM_GRACE_SEC) + 5)
