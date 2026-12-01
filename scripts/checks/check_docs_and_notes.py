#!/usr/bin/env python3
"""Thin mother-repository entrypoint for canonical plugin/scripts/hygiene_checks/check_docs_and_notes.py."""

from pathlib import Path
import sys

_ROOT = Path(__file__).resolve().parents[2]
_PLUGIN_SCRIPTS = str(_ROOT / "plugin/scripts")
if _PLUGIN_SCRIPTS not in sys.path:
    sys.path.insert(0, _PLUGIN_SCRIPTS)

from hygiene_checks.check_docs_and_notes import BUDGETS, NOTES, main as _main  # noqa: E402


def main(argv=None):
    return _main(argv, default_root=_ROOT)


if __name__ == "__main__":
    raise SystemExit(main())
