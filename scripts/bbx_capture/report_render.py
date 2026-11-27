"""Render the BBX audit report and publish private files atomically."""

from collections import Counter
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .audit_contract import FAIL, GROUPS, INSUFFICIENT, PASS, REPORT_SCHEMA, SKIPPED, VERDICTS
from .auditor_input import sanitize


def build_report(mode, rules, metrics, artifacts, provenance):
    counts = Counter(rule["status"] for rule in rules)
    overall = FAIL if counts[FAIL] else INSUFFICIENT if counts[INSUFFICIENT] else PASS
    groups = []
    for group, title in GROUPS:
        summary = Counter(rule["status"] for rule in rules if rule["group"] == group)
        status = FAIL if summary[FAIL] else INSUFFICIENT if summary[INSUFFICIENT] else PASS if summary[PASS] else SKIPPED
        groups.append({"id": group, "title": title, "status": status,
                       "counts": {verdict: summary[verdict] for verdict in VERDICTS}})
    return {"schema": REPORT_SCHEMA, "mode": mode, "overall": overall,
            "counts": {verdict: counts[verdict] for verdict in VERDICTS},
            "groups": groups, "rules": rules, "metrics": metrics, "artifacts": artifacts, "provenance": provenance}


def _markdown(report):
    count = report["counts"]
    lines = [
        "# BBX 合规体检报告", "",
        f"总体结论 **{report['overall']}**，模式 `{report['mode']}`。",
        f"通过 {count[PASS]} 条，违规 {count[FAIL]} 条，证据不足 {count[INSUFFICIENT]} 条，跳过 {count[SKIPPED]} 条。", "",
        "| 规范组 | 结论 | 通过 | 违规 | 证据不足 | 跳过 |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for group in report["groups"]:
        count = group["counts"]
        lines.append(f"| {group['title']} | {group['status']} | {count[PASS]} | "
                     f"{count[FAIL]} | {count[INSUFFICIENT]} | {count[SKIPPED]} |")
    diagnostics = [rule for rule in report["rules"] if rule["status"] in (FAIL, INSUFFICIENT)]
    if diagnostics:
        lines.extend(("", "## 违规与缺证诊断", ""))
        for rule in diagnostics:
            refs = ", ".join(json.dumps(ref, ensure_ascii=False) for ref in rule["refs"])
            location = f"（定位 {refs}）" if refs else ""
            lines.append(f"- **{rule['status']}** `{rule['id']}` {rule['reason']}{location}")
    lines.extend(("", "## 规则明细", ""))
    for rule in report["rules"]:
        lines.append(f"- **{rule['status']}** `{rule['id']}` {rule['title']}")
    lines.extend(("", "## 性能画像", "", "```json",
                  json.dumps(report["metrics"], ensure_ascii=False, indent=2), "```", "",
                  "## 契约与规则基线", "", "```json",
                  json.dumps(report["provenance"], ensure_ascii=False, indent=2), "```", ""))
    return "\n".join(lines)


def private_directory(path):
    path = Path(path)
    if not path.exists():
        if not path.parent.exists():
            private_directory(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)
    return path


def atomic_text(path, text):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def report_documents(report):
    cleaned = sanitize(report)
    json_text = json.dumps(cleaned, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    json_text = json_text.encode("utf-8", errors="backslashreplace").decode("utf-8")
    markdown = _markdown(cleaned).encode("utf-8", errors="backslashreplace").decode("utf-8")
    return cleaned, json_text, sanitize(markdown)


def write_report(directory, documents):
    _, json_text, markdown = documents
    directory = private_directory(directory)
    atomic_text(directory / "report.json", json_text)
    atomic_text(directory / "report.md", markdown)
