#!/usr/bin/env python3
"""Check the plan audit examples against the runtime model policy."""

from pathlib import Path
import re
import shlex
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


def _read_example_doc(path: Path, errors: list[str]) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        errors.append(f"{path}: cannot read plan_audit examples as UTF-8: {exc}")
        return None


def _has_expected_model(command: str, expected: str) -> bool:
    try:
        args = shlex.split(command, comments=True)
    except ValueError:
        return False
    models = []
    for index, arg in enumerate(args):
        if arg == "--":
            break
        if arg == "--model":
            if index + 1 == len(args):
                return False
            models.append(args[index + 1])
        elif arg.startswith("--model="):
            models.append(arg.partition("=")[2])
    return models == [expected]


def _check_skill_examples(skill: Path, text: str, expected: str) -> list[str]:
    errors = []
    examples = _audit_examples(text)
    if not examples or any(not _has_expected_model(line, expected) for line in examples):
        errors.append(f"{skill}: plan_audit CLI examples require --model {expected}")
    models = re.findall(r"""\bmodel\s*=\s*['"]([^'"]+)['"]""", text)
    if not models or any(model != expected for model in models):
        errors.append(f"{skill}: plan_audit default must be {expected}, found {models}")
    defaults = re.findall(r"`(--model(?:\s+[^`]*|=[^`]*)?)`", text)
    if not defaults or any(not _has_expected_model(value, expected) for value in defaults):
        errors.append(f"{skill}: plan_audit default must be {expected}, found {defaults}")
    return errors


def check_plan_audit_models(conductor: Path) -> list[str]:
    expected = resolve_role_turn_policy("plan_audit").model
    errors = []
    skill = conductor / "skills/bbx-plan-max/SKILL.md"
    text = _read_example_doc(skill, errors)
    if text is not None:
        errors.extend(_check_skill_examples(skill, text, expected))

    workflows = conductor / "rules/WORKFLOWS.md"
    text = _read_example_doc(workflows, errors)
    if text is not None and _audit_examples(text):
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
