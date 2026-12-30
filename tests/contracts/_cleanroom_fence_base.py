"""Shared temporary repository fixtures for cleanroom fence tests."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[2]


class CleanroomFenceBase(unittest.TestCase):
    def _boundary_root(self) -> Path:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for layer in ("vocab", "contracts", "boxes", "assembly"):
            (root / layer).mkdir()
        for package in ("primitives", "policies", "ports", "cli"):
            (root / "contracts" / package).mkdir()
        (root / "vocab/sample.py").write_text("import os\n", encoding="utf-8")
        return root
