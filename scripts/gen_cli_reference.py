#!/usr/bin/env python3
"""Update the marked BBX CLI table from the shared parser specification."""

import argparse
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugin"))
from guards.bbx_cli_spec import BBX_SUBCOMMANDS

BEGIN = "<!-- BEGIN GENERATED: bbx-cli-subcommands -->"
END = "<!-- END GENERATED: bbx-cli-subcommands -->"
BLOCK = re.compile(rf"(?m)^{re.escape(BEGIN)}\n(?s:.*?)^{re.escape(END)}$")


def render():
    lines = [BEGIN, "| Subcommand | Operands | Options |", "| --- | --- | --- |"]
    for name, spec in BBX_SUBCOMMANDS.items():
        operands = ["`<repo>`"] if spec.repo else []
        for operand, required in spec.positionals:
            value = f"<{operand}>" if required else f"[{operand}]"
            operands.append(f"`{value}`")
        options = []
        groups = {}
        for option in spec.options:
            value = ""
            if option.takes_value:
                operand = "\\|".join(option.choices) or ("path" if option.file_operand else "value")
                value = f" <{operand}>"
            label = f"`{option.flag}{value}`"
            if option.required:
                label += " (required)"
            if option.default is not None and option.takes_value:
                label += f" (default `{option.default}`)"
            if option.mutex_group:
                groups.setdefault(option.mutex_group, []).append(label)
            else:
                options.append(label)
        options.extend(" or ".join(group) for group in groups.values())
        lines.append(f"| `{name}` | {' '.join(operands) or '—'} | {', '.join(options) or '—'} |")
    return "\n".join([*lines, END])


def default_document():
    candidates = [ROOT / "README.md", ROOT / "plugin/README.md", *(ROOT / "docs").rglob("*.md")]
    marked = [p for p in candidates if p.is_file() and BEGIN in p.read_text(encoding="utf-8")]
    if len(marked) != 1:
        raise ValueError("expected one marked CLI reference document, or select it with --path")
    return marked[0]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true")
    action.add_argument("--write", action="store_true")
    parser.add_argument("--path", type=Path)
    args = parser.parse_args(argv)
    try:
        path = args.path or default_document()
        with path.open(encoding="utf-8", newline="") as stream:
            original = stream.read()
        newline = "\r\n" if "\r\n" in original else "\n"
        normalized = original.replace("\r\n", "\n")
        if normalized.count(BEGIN) != 1 or normalized.count(END) != 1 or not BLOCK.search(normalized):
            raise ValueError(f"{path} needs exactly one pair of generated CLI markers on separate lines")
        expected = BLOCK.sub(lambda _: render(), normalized).replace("\n", newline)
        if expected == original:
            return 0
        if args.write:
            path.write_bytes(expected.encode("utf-8"))
            return 0
        print(f"{path}:1: [cli-reference] generated CLI table is stale -> Fix: run "
              "python3 -B scripts/gen_cli_reference.py --write with the same document path")
    except (OSError, ValueError) as exc:
        print(f"cli-reference: {exc}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
