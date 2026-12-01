#!/usr/bin/env python3
"""Run the plugin's repository layout check against the mother repository."""

from pathlib import Path
import sys

_ROOT = Path(__file__).resolve().parents[2]
_PLUGIN_SCRIPTS = str(_ROOT / "plugin/scripts")
if _PLUGIN_SCRIPTS not in sys.path:
    sys.path.insert(0, _PLUGIN_SCRIPTS)

if __name__ == "__main__":
    sys.dont_write_bytecode = True
from hygiene_checks.check_repo_layout import main as _main  # noqa: E402


def main(argv=None):
    return _main(argv, default_root=_ROOT)


if __name__ == "__main__":
    raise SystemExit(main())
