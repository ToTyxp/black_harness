"""Per-case runtime and CLI fixtures with the same environment for every caller."""

from contextlib import ExitStack, redirect_stdout
from functools import cached_property
from io import StringIO
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from assembly.bbx_cli import main as bbx_main
from assembly.container import build_runtime
from tests._support.fixtures import init_repo
from tests._support.sandbox import reap_sandbox, sandbox_env, scratch_directory


class RuntimeTestBase(unittest.TestCase):
    init_repo = staticmethod(init_repo)

    def setUp(self) -> None:
        stack = self.enterContext(ExitStack())
        self.tmp = stack.enter_context(scratch_directory(prefix="bbx10-"))
        env = sandbox_env(self.tmp)
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        stack.enter_context(patch.object(tempfile, "tempdir", env["TMPDIR"]))
        self.home = self.tmp / "home"
        self.cfg_dir = self.tmp / "cfg"
        self.log_dir = self.tmp / "logs"
        self.addCleanup(reap_sandbox, self.tmp)
        self.addCleanup(self._drain_pool)

    def _drain_pool(self) -> None:
        if (self.cfg_dir / "pool.lock").is_file():
            self.assertTrue(self.runtime.runner.drain_pool(5.0), "Test pool failed to drain")

    @cached_property
    def runtime(self):
        return build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)

    def _local_bbx(self, rt, *args: str, expected_code: int = 0) -> dict:
        with redirect_stdout(StringIO()) as stdout:
            code = bbx_main(args, container=rt)
        receipt = json.loads(stdout.getvalue())
        self.assertEqual(code, expected_code, receipt)
        return receipt
