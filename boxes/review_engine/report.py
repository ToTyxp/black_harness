"""Strict review reports for model turns and reusable archive evidence."""

from pathlib import Path
from typing import Any

from contracts.primitives.json_strict import load_json_strict
from contracts.policies.review_policy import ReviewReportSchemaSpec
from vocab import BbxError


def parse_report(text: str, schema: ReviewReportSchemaSpec) -> dict[str, Any]:
    try:
        report = load_json_strict(text, phase="review")
        if not isinstance(report, dict) or report.keys() != set(schema.required_fields):
            raise ValueError(f"Expected exactly {schema.required_fields}")
        if report["verdict"] not in ("PASS", "ISSUES_FOUND") or type(report["intent_aligned"]) is not bool:
            raise ValueError("Expected a verdict and boolean intent_aligned")
        if report["verdict"] == "PASS" and not report["intent_aligned"]:
            raise ValueError("PASS requires intent alignment")
        if not isinstance(report["problem_summary"], str) or not report["problem_summary"].strip():
            raise ValueError("Expected a nonblank problem_summary")
        for key in ("assumptions", "open_items"):
            if not isinstance(report[key], list) or not all(isinstance(item, str) for item in report[key]):
                raise ValueError(f"Expected a string array for {key}")
        issues = report["issues"]
        if not isinstance(issues, list) or bool(issues) != (report["verdict"] == "ISSUES_FOUND"):
            raise ValueError("ISSUES_FOUND requires blockers and PASS requires an empty issues array")
        for issue in issues:
            if (not isinstance(issue, dict) or issue.keys() != {"severity", "title", "location", "fix"}
                    or not all(isinstance(value, str) and value.strip() for value in issue.values())
                    or issue["severity"] not in schema.blocking_severities):
                raise ValueError("Invalid blocking issue")
        return report
    except (BbxError, ValueError) as exc:
        raise BbxError("review", "INVALID_REVIEW_REPORT", str(exc)) from exc


def archived_report(path: str | None, schema: ReviewReportSchemaSpec) -> dict[str, Any] | None:
    """Incomplete archive evidence cannot justify reducing the review scope."""
    if not path:
        return None
    try:
        return parse_report(Path(path).read_text(encoding="utf-8"), schema)
    except (OSError, ValueError, BbxError):
        return None
