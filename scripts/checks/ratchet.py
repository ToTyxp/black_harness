"""Thin mother-repository re-export of canonical plugin/scripts/hygiene_checks/ratchet.py."""

from pathlib import Path
import sys

_PLUGIN_SCRIPTS = str(Path(__file__).resolve().parents[2] / "plugin/scripts")
if _PLUGIN_SCRIPTS not in sys.path:
    sys.path.insert(0, _PLUGIN_SCRIPTS)

from hygiene_checks.ratchet import Finding, fingerprint, python_fingerprint, read_inventory, verify_inventory  # noqa: E402

__all__ = ["Finding", "fingerprint", "python_fingerprint", "read_inventory", "verify_inventory"]
