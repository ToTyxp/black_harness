"""Check outbound telemetry against the plugin's canonical projection."""

from functools import cache
import json
from pathlib import Path
import runpy


_COUNTERS = {
    "zero_raw_text": ("raw_text_leaks", "raw_leaks", "raw_text_count", "raw_text_leak_count", "raw_leak_count",
                      "contains_raw_text", "has_raw_text", "raw_diag_leaks"),
    "zero_paths": ("path_leaks", "paths_leaked", "path_count", "path_leak_count", "contains_paths", "has_paths"),
    "zero_secrets": ("secret_leaks", "secrets_leaked", "secret_count", "secret_leak_count",
                     "contains_secrets", "has_secrets"),
}


@cache
def _projection():
    source = Path(__file__).resolve().parents[2] / "plugin" / "scripts" / "telemetry_store.py"
    if source.is_file():
        return runpy.run_path(str(source))["to_outbound_allowlist_record"]
    return None


def _records(data, check, frame):
    records = []
    if "outbound_record" in data:
        records.append(data["outbound_record"])
    for key in ("outbound_records", "records"):
        if key in data:
            if not isinstance(data[key], list):
                check.fail("triage 出站记录不是白名单记录列表", [frame])
            else:
                records.extend(data[key])
    if not records:
        return False
    project = _projection()
    if project is None:
        check.need("telemetry_store 出站白名单", [frame])
        return False
    for record in records:
        if not isinstance(record, dict) or json.dumps(record, sort_keys=True) != json.dumps(project(record), sort_keys=True):
            check.fail("triage 出站记录含白名单外字段或字段值不合规", [frame])
            return False
    return True


def triage(ev, check):
    key = "triage_outbound_check"
    for frame in ev.get(key, "triage_outbound"):
        data = frame.data
        records_verified = _records(data, check, frame)
        complete = True
        for flag, aliases in _COUNTERS.items():
            values = [data[name] for name in aliases if name in data and data[name] is not None]
            if (flag in data and data[flag] is not True) or any(
                value is not False and not (type(value) is int and value == 0) for value in values
            ):
                check.fail("triage 出站存在原文、路径或密钥泄漏", [frame])
            elif not records_verified and flag not in data and not values:
                check.need(flag, [frame])
                complete = False
        if complete:
            check.cover(key, [frame])
    integrity = ev.source_integrity()
    if integrity["redaction_failed"]:
        check.fail("原始 capture.jsonl 存在未脱敏凭据",
                   ev.capture_leaks or [{"artifact": "manifest.json"}])
    elif integrity["capture_complete"]:
        check.cover("capture_redaction", [{"artifact": "capture.jsonl"}])
    else:
        check.need("完整的源 capture.jsonl")
