"""MCP argument transport and cancellation margins."""

import json
from math import ceil
from unittest import TestCase

from contracts.cli.cli_contract import MCP_CHILD_TERM_GRACE_SEC, MCP_SHUTDOWN_GRACE_SEC, mcp_args_to_cli_argv
from contracts.policies.model_policy import DETACH_TIMEOUT_SEC, STALLED_DETACH_TIMEOUT_SEC


class McpTransportTests(TestCase):
    def test_large_patch_stays_off_argv(self):
        patch = {"context_refs": [f"目录/{i}.py" for i in range(12000)]}
        argv, stdin = mcp_args_to_cli_argv("update-spec", {
            "repo": "/repo", "run_id": "run", "slice_id": "slice", "patch": patch,
        })
        self.assertEqual(argv, ["update-spec", "--patch=-", "--", "/repo", "run", "slice"])
        self.assertEqual(json.loads(stdin), patch)


class McpDeadlineTests(TestCase):
    def test_shutdown_allows_child_to_finish_detach(self):
        self.assertEqual((DETACH_TIMEOUT_SEC, STALLED_DETACH_TIMEOUT_SEC), (5.0, 30.0))
        self.assertEqual(MCP_CHILD_TERM_GRACE_SEC, DETACH_TIMEOUT_SEC + 4.0)
        self.assertEqual(MCP_SHUTDOWN_GRACE_SEC, ceil(MCP_CHILD_TERM_GRACE_SEC) + 5)
