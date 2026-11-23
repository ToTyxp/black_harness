"""Load the runtime's shared V9 ledger and guard contracts."""

from pathlib import Path
import sys

_PLUGIN = Path(__file__).resolve().parents[2] / "plugin"
for _source in (_PLUGIN, _PLUGIN / "runtime", _PLUGIN / "scripts"):
    if str(_source) not in sys.path:
        sys.path.insert(0, str(_source))

import bbx_ledger as ledger
from guards import git_fence, policy, shell_guard
from bbx_schema import SchemaError

__all__ = ["ledger", "git_fence", "policy", "shell_guard", "SchemaError"]
