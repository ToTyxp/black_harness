#!/usr/bin/env python3
"""Verify MCP tool schemas stay compatible with Antigravity's linear-time regex validator."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys
from typing import Any, Iterator, Mapping, Sequence

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from contracts.cli.cli_contract import BBX_SUBCOMMANDS, build_mcp_tool_schemas, mcp_args_to_cli_argv


_DICT_SCHEMA_KEYS = ("properties", "$defs", "definitions", "dependentSchemas")
_SINGLE_SCHEMA_KEYS = (
    "additionalProperties",
    "additionalItems",
    "contains",
    "not",
    "if",
    "then",
    "else",
    "propertyNames",
)
_LIST_SCHEMA_KEYS = ("allOf", "anyOf", "oneOf", "prefixItems")
_RE2_INLINE_FLAGS = re.compile(r"^[imsU-]+(?::|\))")
_QUANTIFIER_BRACE = re.compile(r"^\{\d+(?:,\d*)?\}")


@dataclass(frozen=True)
class Finding:
    location: str
    reason: str
    fix: str

    def format(self) -> str:
        return f"contracts/cli/cli_contract.py:1: [mcp-schemas] {self.location}: {self.reason} -> Fix: {self.fix}"


def check_regex_compatibility(pattern: str) -> list[str]:
    """Return reasons why a JSON Schema regex is invalid or unsupported by RE2-class validators."""
    if not isinstance(pattern, str):
        return ["pattern must be a string"]

    issues: list[str] = []
    try:
        re.compile(pattern)
    except (re.error, OverflowError) as exc:
        issues.append(f"invalid regular expression ({exc})")
        return issues

    in_char_class = False
    char_class_start = -1
    prev_was_quantifier = False
    index = 0
    length = len(pattern)

    while index < length:
        ch = pattern[index]

        if ch == "\\":
            if index + 1 >= length:
                break
            nxt = pattern[index + 1]
            if not in_char_class:
                if nxt in "123456789":
                    issues.append(f"unsupported backreference '\\{nxt}' at index {index}")
                elif nxt == "k" and index + 2 < length and pattern[index + 2] in "<'":
                    issues.append(f"unsupported named backreference '\\k{pattern[index + 2]}...' at index {index}")
                elif nxt == "g" and index + 2 < length and (
                    pattern[index + 2] in "<{" or pattern[index + 2].isdigit()
                ):
                    issues.append(f"unsupported backreference '\\g...' at index {index}")
            prev_was_quantifier = False
            index += 2
            continue

        if in_char_class:
            # Handle POSIX character classes like [:alpha:] inside [...].
            if ch == "[" and index + 1 < length and pattern[index + 1] in ":.=":
                delim = pattern[index + 1]
                close = pattern.find(f"{delim}]", index + 2)
                if close != -1:
                    index = close + 2
                    continue
            if ch == "]" and index > char_class_start:
                in_char_class = False
            index += 1
            continue

        if ch == "[":
            in_char_class = True
            # A leading ']' right after '[' or '[^' is literal, not the closing bracket.
            char_class_start = index + 2 if (index + 1 < length and pattern[index + 1] == "^") else index + 1
            prev_was_quantifier = False
            index += 1
            continue

        if ch == "(" and index + 1 < length and pattern[index + 1] == "?":
            rest = pattern[index + 2:]
            if rest.startswith("="):
                issues.append(f"unsupported positive lookahead '(?=...)' at index {index}")
            elif rest.startswith("!"):
                issues.append(f"unsupported negative lookahead '(?!...)' at index {index}")
            elif rest.startswith("<="):
                issues.append(f"unsupported positive lookbehind '(?<=...)' at index {index}")
            elif rest.startswith("<!"):
                issues.append(f"unsupported negative lookbehind '(?<!...)' at index {index}")
            elif rest.startswith(">"):
                issues.append(f"unsupported atomic group '(?>...)' at index {index}")
            elif rest.startswith("P="):
                issues.append(f"unsupported named backreference '(?P=...)' at index {index}")
            elif rest.startswith("("):
                issues.append(f"unsupported conditional group '(?(...)...)' at index {index}")
            elif rest.startswith("#"):
                issues.append(f"unsupported inline comment '(?#...)' at index {index}")
            elif rest.startswith((":", "P<")) or _RE2_INLINE_FLAGS.match(rest):
                pass
            else:
                token = rest[:2] if rest else ""
                issues.append(f"unsupported group construct '(?{token}...)' at index {index}")
            prev_was_quantifier = False
            index += 2
            continue

        if prev_was_quantifier and ch == "+":
            issues.append(f"unsupported possessive quantifier at index {index}")
            prev_was_quantifier = False
            index += 1
            continue

        if ch in "*+?":
            prev_was_quantifier = True
            index += 1
            continue

        if ch == "{":
            brace_match = _QUANTIFIER_BRACE.match(pattern[index:])
            if brace_match:
                prev_was_quantifier = True
                index += brace_match.end()
                continue

        prev_was_quantifier = False
        index += 1

    return issues


def _walk_schema(schema: Any, path: str) -> Iterator[Finding]:
    if path == "bbx_update_spec.inputSchema.properties.patch.properties.read_pins":
        yield Finding(path, "update-spec cannot change read_pins", "declare read_pins on submit only")
    if not isinstance(schema, Mapping):
        return

    if "pattern" in schema:
        pattern = schema["pattern"]
        for reason in check_regex_compatibility(pattern):
            yield Finding(
                f"{path}.pattern",
                f"{reason} (pattern={pattern!r})",
                "rewrite pattern without lookarounds, backreferences, atomic groups, or possessive quantifiers",
            )

    if "patternProperties" in schema:
        pattern_props = schema["patternProperties"]
        if not isinstance(pattern_props, Mapping):
            yield Finding(
                f"{path}.patternProperties",
                "patternProperties must be an object",
                "use a JSON object mapping RE2-compatible regex keys to subschemas",
            )
        else:
            for key, subschema in pattern_props.items():
                for reason in check_regex_compatibility(key):
                    yield Finding(
                        f"{path}.patternProperties[{key!r}]",
                        f"{reason} (pattern={key!r})",
                        "rewrite patternProperties key without lookarounds, backreferences, or possessive quantifiers",
                    )
                yield from _walk_schema(subschema, f"{path}.patternProperties[{key!r}]")

    for key in _DICT_SCHEMA_KEYS:
        mapping = schema.get(key)
        if isinstance(mapping, Mapping):
            for name, subschema in mapping.items():
                yield from _walk_schema(subschema, f"{path}.{key}.{name}")

    items = schema.get("items")
    if isinstance(items, Mapping):
        yield from _walk_schema(items, f"{path}.items")
    elif isinstance(items, list):
        for idx, subschema in enumerate(items):
            yield from _walk_schema(subschema, f"{path}.items[{idx}]")

    for key in _SINGLE_SCHEMA_KEYS:
        subschema = schema.get(key)
        if isinstance(subschema, Mapping):
            yield from _walk_schema(subschema, f"{path}.{key}")

    for key in _LIST_SCHEMA_KEYS:
        seq = schema.get(key)
        if isinstance(seq, list):
            for idx, subschema in enumerate(seq):
                yield from _walk_schema(subschema, f"{path}.{key}[{idx}]")


def _delegate_schema_matches_cli(schema: Mapping[str, Any]) -> bool:
    """Probe each variant against CLI validation without duplicating action permissions."""
    options = {opt.flag[2:].replace("-", "_"): opt for opt in BBX_SUBCOMMANDS["delegate"].options}
    actions = set(options["action"].choices or ())
    common = {"repo", "branch", "action"}
    try:
        props = schema["properties"]
        if (not actions or set(props) != {"repo", *options} or set(schema["required"]) != common
                or schema["additionalProperties"] is not False or set(props["action"]["enum"]) != actions
                or props["allow"]["minItems"] != 1):
            return False
        for key in ("repo", "branch", "action", "deputy_id", "goal", "gate", "draft_sha", "reason"):
            if props[key]["type"] != "string":
                return False
        for key in ("allow", "read_pins", "protect"):
            if props[key]["type"] != "array" or props[key]["items"]["type"] != "string":
                return False
        group, = schema["allOf"]
        for variant in group["oneOf"]:
            fields = variant["properties"]
            action, = fields["action"]["enum"]
            actions.remove(action)
            required = set(variant["required"])
            if ("action" not in required or not (common | required) <= fields.keys()
                    or not fields.keys() <= props.keys() or variant["additionalProperties"] is not False):
                return False
            sample = {key: opt.choices[0] if opt.choices else "x" for key, opt in options.items()}
            sample.update(repo="/repo", action=action, allow=["src/**"], read_pins=["a"], protect=["b"],
                          max_attempts=2, max_parallel=1, deadline_ts=123.5, draft_sha="a" * 40,
                          branch="feat/task" if action == "open" else "feat/task--dep-x")
            minimal = {key: sample[key] for key in common | required}
            mcp_args_to_cli_argv("delegate", minimal)
            for key in options.keys() - common:
                probe = {**minimal, key: sample[key]}
                if key in required:
                    del probe[key]
                try:
                    mcp_args_to_cli_argv("delegate", probe)
                    accepted = True
                except ValueError:
                    accepted = False
                if accepted != (key in fields and key not in required):
                    return False
        return not actions
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def check_tool_schemas(tools: Sequence[Mapping[str, Any]]) -> list[Finding]:
    """Validate a sequence of MCP tool definitions for host toolbox compatibility."""
    findings: list[Finding] = []
    if not isinstance(tools, Sequence) or isinstance(tools, (str, bytes)) or not tools:
        return [Finding("tools", "MCP tool list is empty or invalid", "export at least one MCP tool definition")]

    try:
        json.dumps(tools, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        return [Finding("tools", f"MCP tool schemas are not strict JSON ({exc})", "emit plain JSON-serializable values")]

    seen_names: set[str] = set()
    for idx, tool in enumerate(tools):
        if not isinstance(tool, Mapping):
            findings.append(Finding(f"tools[{idx}]", "tool entry must be an object", "emit a tool definition dict"))
            continue
        name = tool.get("name")
        if not isinstance(name, str) or not name.strip():
            findings.append(Finding(f"tools[{idx}].name", "tool name must be a nonempty string", "set a valid tool name"))
            label = f"tools[{idx}]"
        else:
            label = name
            if name in seen_names:
                findings.append(Finding(label, f"duplicate MCP tool name {name!r}", "keep MCP tool names unique"))
            seen_names.add(name)

        description = tool.get("description")
        if not isinstance(description, str) or not description.strip():
            findings.append(Finding(f"{label}.description", "tool description must be a nonempty string", "add a tool description"))

        input_schema = tool.get("inputSchema")
        if not isinstance(input_schema, Mapping) or input_schema.get("type") != "object":
            findings.append(
                Finding(f"{label}.inputSchema", "inputSchema must be a JSON Schema object with type='object'", "define an object inputSchema")
            )
            continue
        findings.extend(_walk_schema(input_schema, f"{label}.inputSchema"))
        if label == "bbx_delegate" and not _delegate_schema_matches_cli(input_schema):
            findings.append(Finding(label, "delegate schema disagrees with CLI actions",
                                    "align required and permitted arguments with the delegate grammar"))

        if "outputSchema" in tool:
            findings.extend(_walk_schema(tool["outputSchema"], f"{label}.outputSchema"))

    if "bbx_branch" in seen_names and "bbx_delegate" not in seen_names:
        findings.append(Finding("bbx_delegate", "missing delegate tool", "expose delegate in MCP"))
    return findings


def main() -> int:
    findings = check_tool_schemas(build_mcp_tool_schemas())
    for finding in findings:
        print(finding.format())
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
