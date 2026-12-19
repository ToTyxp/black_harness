#!/usr/bin/env python3
"""Check the plan audit examples against the runtime model policy."""

from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
if not __package__:
    sys.path.insert(0, str(ROOT))

from contracts.policies.model_policy import resolve_role_turn_policy


def check_plan_audit_models(conductor: Path) -> list[str]:
    expected = resolve_role_turn_policy("plan_audit").model
    errors = []
    for relative in ("skills/bbx-plan-max/SKILL.md", "rules/WORKFLOWS.md"):
        path = conductor / relative
        text = path.read_text(encoding="utf-8")
        examples = [line for line in text.splitlines() if "bbx exec " in line and "PLAN_AUDIT_PROMPT.md" in line]
        if not examples or any(re.findall(r"--model\s+(\S+)", line) != [expected] for line in examples):
            errors.append(f"{path}: plan_audit CLI examples require --model {expected}")
        if path.name == "SKILL.md":
            for pattern in (r"""\bmodel\s*=\s*['"]([^'"]+)['"]""", r"`--model\s+([^`]+)`"):
                models = re.findall(pattern, text)
                if not models or any(model != expected for model in models):
                    errors.append(f"{path}: plan_audit default must be {expected}, found {models}")
    return errors


def main():
    findings = check_plan_audit_models(ROOT / "boxes/conductor")
    for finding in findings:
        print(finding, file=sys.stderr)
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
