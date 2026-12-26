#!/usr/bin/env python3
"""Check the plan audit examples against the runtime model policy."""

from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
if not __package__:
    sys.path.insert(0, str(ROOT))

from contracts.policies.model_policy import (
    MAX_TURN_TIMEOUT_SEC, VALID_REASONING_EFFORTS, resolve_role_turn_policy, resolve_turn_timeouts,
)


def _audit_examples(text: str) -> list[str]:
    lines = text.replace("\\\n", " ").splitlines()
    return [line for line in lines if re.search(r"\bbbx\s+exec\b.*PLAN_AUDIT_PROMPT\.md", line)]


def check_plan_audit_models(conductor: Path) -> list[str]:
    expected = resolve_role_turn_policy("plan_audit").model
    errors = []
    skill = conductor / "skills/bbx-plan-max/SKILL.md"
    text = skill.read_text(encoding="utf-8")
    examples = _audit_examples(text)
    if not examples or any(re.findall(r"--model\s+(\S+)", line) != [expected] for line in examples):
        errors.append(f"{skill}: plan_audit CLI examples require --model {expected}")
    for pattern in (r"""\bmodel\s*=\s*['"]([^'"]+)['"]""", r"`--model\s+([^`]+)`"):
        models = re.findall(pattern, text)
        if not models or any(model != expected for model in models):
            errors.append(f"{skill}: plan_audit default must be {expected}, found {models}")

    workflows = conductor / "rules/WORKFLOWS.md"
    if _audit_examples(workflows.read_text(encoding="utf-8")):
        errors.append(f"{workflows}: keep plan_audit CLI examples only in {skill}")
    return errors


def main():
    findings = check_plan_audit_models(ROOT / "boxes/conductor")
    if max(resolve_turn_timeouts("exec", effort).max_sec for effort in VALID_REASONING_EFFORTS) != MAX_TURN_TIMEOUT_SEC:
        findings.append("MAX_TURN_TIMEOUT_SEC must match the largest resolved effort deadline")
    for finding in findings:
        print(finding, file=sys.stderr)
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
