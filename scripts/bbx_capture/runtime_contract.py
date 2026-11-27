"""Load shared V9 runtime contracts and identify the audit baseline."""

from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import sys

if __package__:
    from . import audit_contract
    from .capture_schema import SCHEMA_VERSION
else:
    import audit_contract
    from capture_schema import SCHEMA_VERSION

_PLUGIN = Path(__file__).resolve().parents[2] / "plugin"
for _source in (_PLUGIN, _PLUGIN / "runtime", _PLUGIN / "scripts"):
    if str(_source) not in sys.path:
        sys.path.insert(0, str(_source))

import bbx_ledger as ledger
from guards import git_fence, policy, pool_approval, shell_guard
from bbx_schema import SchemaError

__all__ = ["ledger", "git_fence", "policy", "pool_approval", "shell_guard", "SchemaError",
           "PROMPT_FILES", "prompt_hashes", "instruction_hashes", "contract_provenance"]

PROMPT_FILES = {
    "worker": "WORKER_AGENTS.md",
    "reviewer": "REVIEWER_PROMPT.md",
    "code_reviewer": "CODE_REVIEW_PROMPT.md",
}


def prompt_hashes(plugin_root, *, strict=False):
    hashes = {}
    if plugin_root is None:
        return hashes
    root = Path(plugin_root)
    for role, filename in PROMPT_FILES.items():
        locations = ("runtime/prompts",) if strict else ("runtime/prompts", "prompts", "")
        for directory in locations:
            path = root / directory / filename
            try:
                content = path.read_bytes()
            except FileNotFoundError:
                if strict:
                    raise
                continue
            hashes[f"{role}_sha256"] = hashlib.sha256(content).hexdigest()
            break
    return hashes


def instruction_hashes(instructions):
    body = instructions.rstrip("\r\n")
    return {hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()
            for text in (instructions, body, body + "\n")}


def contract_provenance(plugin_root=_PLUGIN):
    try:
        plugin = json.loads((Path(plugin_root) / "plugin.json").read_bytes())
        version = plugin.get("version") if isinstance(plugin, dict) else None
    except (OSError, ValueError):
        version = None
    rules = json.dumps([asdict(spec) for spec in audit_contract.RULE_SPECS], sort_keys=True, separators=(",", ":"))
    return {
        "plugin_version": version if isinstance(version, str) else None,
        "capture_schema": SCHEMA_VERSION,
        "bundle_schema": audit_contract.BUNDLE_SCHEMA,
        "report_schema": audit_contract.REPORT_SCHEMA,
        "contract_sha256": hashlib.sha256(Path(audit_contract.__file__).read_bytes()).hexdigest(),
        "rule_baseline_sha256": hashlib.sha256(rules.encode()).hexdigest(),
    }
