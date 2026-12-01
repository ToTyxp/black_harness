"""Exercise review checkout isolation and Git path classification."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.test_v9_core_and_guards import git_fence


class CheckoutFenceTests(unittest.TestCase):
    def test_dynamic_route_segments_are_literal(self):
        for route in ("[id]", "[...slug]", "[[...id]]", "[item_id-2]"):
            pattern = f"app/{route}/page.tsx"
            with self.subTest(route=route):
                self.assertTrue(git_fence.match_scope_pattern(pattern, pattern))
                for sibling in ("i", "d", "slug"):
                    self.assertFalse(git_fence.match_scope_pattern(f"app/{sibling}/page.tsx", pattern))
        self.assertTrue(git_fence.match_scope_pattern("packages/api/x.py", "packages/**/[xy].py"))
        self.assertFalse(git_fence.match_scope_pattern("packages/api/z.py", "packages/**/[xy].py"))

    def test_topology_expands_links_before_dotdot_and_rejects_cycles(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "dir").mkdir()
            (root / "dir" / "up").symlink_to("..")
            (root / "escape").symlink_to("dir/up/../outside")
            (root / "absolute").symlink_to(root / "dir")
            (root / "loop").symlink_to("dir/up/loop")
            (root / "reuse").symlink_to("dir/up/dir/up/missing")
            paths = [Path(name) for name in ("escape", "absolute", "loop", "reuse", "dir/up")]
            fd = os.open(root, git_fence.DIRECTORY_NOFOLLOW)
            try:
                with patch.object(Path, "resolve", side_effect=AssertionError("resolver probed filesystem paths")):
                    self.assertEqual(git_fence.checkout_symlink_escapes(fd, paths), set(paths[:3]))
            finally:
                os.close(fd)
            with self.assertRaisesRegex(git_fence.SchemaError, "Checkout symlink leaves the tree"):
                git_fence.check_checkout_symlinks(root)
