#!/usr/bin/env python3
"""Generate the architecture inventory from repository paths and Python syntax."""

import argparse
import ast
from pathlib import Path
import re
import sys


ROOT = Path(__file__).resolve().parents[1]
OVERVIEW = "docs/architecture.md"
BEGIN = "<!-- BEGIN GENERATED: bbx-architecture-index -->"
END = "<!-- END GENERATED: bbx-architecture-index -->"
BLOCK = re.compile(rf"(?m)^{re.escape(BEGIN)}(?P<newline>\r?\n)(?s:.*?)^{re.escape(END)}(?=\r?$)")


def box_paths(root):
    return sorted(f"boxes/{path.name}/" for path in (root / "boxes").glob("*")
                  if path.is_dir() and path.name != "__pycache__" and not path.name.startswith("."))


def module_paths(root, directory):
    return sorted(path.relative_to(root).as_posix() for path in (root / directory).glob("*.py")
                  if path.is_file() and path.name != "__init__.py")


def _tree(path):
    return ast.parse(path.read_bytes(), filename=str(path))


def _protocol(base):
    if isinstance(base, ast.Subscript):
        base = base.value
    return (isinstance(base, ast.Name) and base.id == "Protocol"
            or isinstance(base, ast.Attribute) and base.attr == "Protocol")


def _ports(path):
    return sorted(node.name for node in _tree(path).body
                  if isinstance(node, ast.ClassDef) and node.name.endswith("Port")
                  and not node.name.startswith("_") and any(map(_protocol, node.bases)))


def _modules(root, directory):
    entries = []
    for file in module_paths(root, directory):
        entry = f"`{Path(file).name}`"
        if directory == "contracts/ports" and (ports := _ports(root / file)):
            entry += " → " + ", ".join(f"`{name}`" for name in ports)
        entries.append(entry)
    return "、".join(entries) or "—"


def render(root=ROOT):
    lines = [BEGIN, "| 四层模块 | 文件、公开 Port 或盒类型 |", "| --- | --- |"]
    for directory in ("vocab", "contracts/primitives", "contracts/policies", "contracts/ports", "contracts/cli"):
        lines.append(f"| `{directory}/` | {_modules(root, directory)} |")
    for box in box_paths(root):
        has_python = any(path.is_file() for path in (root / box).glob("*.py"))
        lines.append(f"| `{box}` | {'Python 运行盒' if has_python else '非 Python 插件包'} |")
    lines.extend([f"| `assembly/` | {_modules(root, 'assembly')} |", "",
                  "| 策略真源与静态门禁 | 类型或说明 |", "| --- | --- |"])
    for path in sorted(root.glob("*.json")):
        if not path.is_file():
            continue
        if path.name.endswith("-policy.json"):
            lines.append(f"| `{path.name}` | 策略 |")
        elif path.name in {"repo-layout.json", "doc-budgets.json"}:
            lines.append(f"| `{path.name}` | 配置 |")
    for path in sorted((root / "scripts/checks").glob("check_*.py")):
        if path.is_file():
            doc = ast.get_docstring(_tree(path)) or "—"
            summary = doc.splitlines()[0].replace("|", r"\|")
            lines.append(f"| `scripts/checks/{path.name}` | {summary} |")
    return "\n".join([*lines, END])


def marked_block(source):
    block = BLOCK.search(source)
    if source.count(BEGIN) != 1 or source.count(END) != 1 or block is None:
        raise ValueError("expected exactly one pair of bbx-architecture-index markers on separate lines")
    return block


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true")
    action.add_argument("--write", action="store_true")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--path", type=Path, default=Path(OVERVIEW))
    args = parser.parse_args(argv)
    path = args.root / args.path
    try:
        original = path.read_bytes().decode("utf-8")
        block = marked_block(original)
        generated = render(args.root).replace("\n", block["newline"])
        if block[0] == generated:
            return 0
        if args.write:
            path.write_bytes((original[:block.start()] + generated + original[block.end():]).encode("utf-8"))
            return 0
        print(f"{path}:1: [architecture-index] generated tables are stale -> Fix: run "
              "python3 -B scripts/gen_architecture_index.py --write with the same root and path")
    except (OSError, SyntaxError, ValueError) as exc:
        print(f"{path}: [architecture-index] {exc}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
