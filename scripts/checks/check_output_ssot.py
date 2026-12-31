#!/usr/bin/env python3
"""Enforce output ownership, explicit receipt encoding and command projection boundaries."""

import ast
from pathlib import Path

if __package__:
    from ._common import Finding, LAYERS, call_aliases, call_name, run_repository_gate
else:
    from _common import Finding, LAYERS, call_aliases, call_name, run_repository_gate


EGRESS = "assembly/egress.py"
GRAMMAR = "contracts/cli/_cli_grammar.py"
CODEC = "contracts/cli/receipt_contract.py"
ENTRIES = {f"assembly/{name}.py" for name in (
    "bbx_cli", "bbx_mcp", "runtime_hook", "codex_hook", "codex_project", "bbx_job_host",
)}
DIAGNOSTICS = {EGRESS, "boxes/codex_runner/daemon.py", "boxes/codex_runner/transport.py"}
PORTS = {"emit_cli_receipt", "emit_mcp_frame", "emit_hook_json", "write_output_file", "emit_diag_stderr"}
FAMILIES = ("observe", "control", "delivery", "turn", "error")
INTERNAL = {
    "metrics", "usage", "token_usage", "usage_metrics", "input_tokens", "output_tokens", "cached_input_tokens",
    "reasoning_output_tokens", "total_tokens", "cost", "cost_usd", "duration_ms", "elapsed_ms", "timings",
    "preflight_gate_ms", "review_llm_ms", "preflight_checks", "findings", "slice_dispositions", "deliverables",
    "ticket_defaults", "binding", "billing", "accounting", "ledger", "ledger_event_id",
}
ENCODER = "encode_cli_receipt"
STREAMS = {"stdout", "__stdout__", "stderr", "__stderr__"}
WRITES = {"write", "writelines", "write_text", "write_bytes", "write_json", "atomic_write", "replace", "print"}
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _bindings(body):
    values = {}
    for stmt in body:
        if isinstance(stmt, ast.Assign):
            targets = stmt.targets
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets = [stmt.target]
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                values[target.id] = stmt.value
    return values


def _table(node):
    if isinstance(node, ast.Call) and call_name(node.func, {}) == 'MappingProxyType':
        node = node.args[0]
    if not isinstance(node, ast.Dict):
        raise ValueError('expected a declarative dictionary')
    result = {}
    for key, value in zip(node.keys, node.values):
        name = ast.literal_eval(key)
        if not isinstance(name, str) or name in result:
            raise ValueError(f'invalid or duplicate table key {name!r}')
        result[name] = value
    return result


def _strings(node, env):
    if isinstance(node, ast.Name):
        return _strings(env[node.id], env)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'split':
        return _strings(node.func.value, env).split()
    return ast.literal_eval(node)


def _field_names(node, env):
    """Follow mapping spreads at this depth only. Child rules can contain arbitrary user IDs."""
    if isinstance(node, ast.Name):
        return _field_names(env[node.id], env)
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        return set().union(*(_field_names(item, env) for item in node.values))
    if isinstance(node, ast.Constant) and node.value is None:
        return set()
    if isinstance(node, ast.Dict):
        names = set()
        for key, value in zip(node.keys, node.values):
            if key is None:
                names.update(_field_names(value, env))
            else:
                names.add(ast.literal_eval(key))
        return names
    if isinstance(node, ast.DictComp):
        # The GC specification forms a Cartesian product of prefixes and resource kinds.
        if not isinstance(node.key, ast.BinOp) or not isinstance(node.key.op, ast.Add):
            raise ValueError('unsupported computed receipt key')
        parts = {g.target.id: _strings(g.iter, env) for g in node.generators}
        return {a + b for a in parts[node.key.left.id] for b in parts[node.key.right.id]}
    if isinstance(node, ast.Call):
        name = call_name(node.func, {})
        if name == 'MappingProxyType':
            return _field_names(node.args[0], env)
        if name == '_keys':
            names = set(_strings(node.args[0], env).split()) if node.args else set()
            for kw in node.keywords:
                if kw.arg is None:
                    names.update(_field_names(kw.value, env))
                elif kw.arg == 'names':
                    names.update(_strings(kw.value, env).split())
                else:
                    names.add(kw.arg)
            return names
    raise ValueError(f'cannot determine top-level fields at line {node.lineno}')


def _spec_fields(node, env, factory):
    if isinstance(node, ast.Name):
        node = env[node.id]
    if isinstance(node, ast.Call) and call_name(node.func, {}) == '_spec':
        # Resolve the factory's actual public and failure spreads, including shared error fields.
        env = {**env, 'family': node.args[0], 'fields': node.args[1], 'failure': ast.Constant(None),
               **{kw.arg: kw.value for kw in node.keywords}, **_bindings(factory.body)}
        node = next(stmt.value for stmt in factory.body if isinstance(stmt, ast.Return))
    if not isinstance(node, ast.Call) or call_name(node.func, {}) != 'ReceiptSpec':
        raise ValueError('expected ReceiptSpec')
    family = _strings(node.args[0], env)
    fields = _field_names(node.args[1], env) | _field_names(node.args[2], env)
    return family, fields


def _contract_findings(grammar, codec):
    commands = _table(_bindings(grammar.body)['BBX_SUBCOMMANDS'])
    env = _bindings(codec.body)
    families = env['OUTPUT_FAMILIES']
    if ast.literal_eval(families) != FAMILIES:
        yield Finding(CODEC, families.lineno, 'OUTPUT_FAMILIES mismatch', f'use {FAMILIES}')
    specs = _table(env['RECEIPT_SPECS'])
    expected = set(commands) | {'error'}
    if len(commands) != 18 or 'error' in commands or set(specs) != expected:
        yield Finding(CODEC, env['RECEIPT_SPECS'].lineno,
                      f'RECEIPT_SPECS coverage mismatch: missing={sorted(expected - specs.keys())}, '
                      f'extra={sorted(specs.keys() - expected)}', 'cover exactly 18 BBX_SUBCOMMANDS plus error')
    factory = next(stmt for stmt in codec.body if isinstance(stmt, ast.FunctionDef) and stmt.name == '_spec')
    used = set()
    for command, node in specs.items():
        family, fields = _spec_fields(node, env, factory)
        used.add(family)
        if family not in FAMILIES or (family == 'error') != (command == 'error'):
            yield Finding(CODEC, node.lineno, f'invalid family {family!r} for {command}', 'use a declared receipt family')
        forbidden = INTERNAL
        if command in {'wait', 'run', 'reverify'}:
            forbidden = forbidden | {'verify'}
        elif command == 'review':
            forbidden = forbidden | {'out_path', 'main_base_sha'}
        for key in sorted(fields & forbidden):
            yield Finding(CODEC, node.lineno, f'forbidden top-level receipt key {command}.{key}',
                          'remove the field from both public and failure projections')
    if used != set(FAMILIES):
        yield Finding(CODEC, families.lineno, 'receipt family coverage mismatch', 'use all five OUTPUT_FAMILIES')


def _stream(node, modules, imports):
    if isinstance(node, ast.Name):
        return imports.get(node.id)
    if isinstance(node, ast.Attribute):
        owner, name = node.value, node.attr
    elif isinstance(node, ast.Call) and call_name(node.func, {}) == 'getattr' and node.args:
        owner, name = node.args[0], call_name(node, {})
    else:
        return None
    if isinstance(owner, ast.Name) and owner.id in modules and name in STREAMS:
        return name
    return None


def _port_findings(tree, aliases):
    declaration = _bindings(tree.body).get('EGRESS_PORTS')
    value = declaration
    if isinstance(value, ast.Call) and call_name(value.func, {}) in {'frozenset', 'set', 'tuple'}:
        value = value.args[0] if value.args else None
    items = value.elts if isinstance(value, (ast.Tuple, ast.List, ast.Set)) else []
    declared = {item.id if isinstance(item, ast.Name) else getattr(item, 'value', None) for item in items
                if isinstance(item, (ast.Name, ast.Constant))}
    writers = set()
    for stmt in tree.body:
        if not isinstance(stmt, FUNCTIONS) or stmt.name.startswith('_'):
            continue
        for node in ast.walk(stmt):
            if not isinstance(node, ast.Call):
                continue
            name = call_name(node.func, aliases)
            if name in WRITES or name and name.startswith('atomic_write_'):
                writers.add(stmt.name)
                break
    if declared != PORTS or len(items) != len(PORTS) or writers != declared:
        yield Finding(EGRESS, getattr(declaration, 'lineno', 1),
                      f'EGRESS_PORTS mismatch: declared={sorted(map(str, declared))}, writers={sorted(writers)}',
                      'keep exactly the five registered public writers and no additional output port')


def _parser_findings(file, nodes, aliases):
    for node in nodes:
        if isinstance(node, ast.Call) and call_name(node.func, aliases) == 'ArgumentParser':
            yield Finding(file, node.lineno, 'bare ArgumentParser can write help or errors',
                          'use a parser with controlled help and error handling')
        if not isinstance(node, ast.ClassDef) or not any(
                call_name(base, aliases) == 'ArgumentParser' for base in node.bases):
            continue
        methods = {stmt.name for stmt in node.body if isinstance(stmt, FUNCTIONS)}
        if '_print_message' in methods:
            continue
        calls = [item for item in nodes if isinstance(item, ast.Call) and call_name(item.func, aliases) == node.name]
        def no_help(call):
            return any(k.arg == 'add_help' and isinstance(k.value, ast.Constant) and k.value.value is False
                       for k in call.keywords)
        init_disables_help = any(isinstance(item, ast.Call) and call_name(item.func, aliases) == '__init__'
                                 and no_help(item) for item in ast.walk(node))
        if 'error' not in methods or not (init_disables_help or calls and all(map(no_help, calls))):
            yield Finding(file, node.lineno, f'{node.name} inherits ArgumentParser output',
                          'override _print_message or disable help and override error')


def findings(file, source):
    try:
        tree = ast.parse(source, filename=file)
    except SyntaxError as exc:
        yield Finding(file, exc.lineno or 1, exc.msg, 'repair Python syntax')
        return
    nodes = tuple(ast.walk(tree))
    aliases = call_aliases(nodes, (ENCODER, 'ArgumentParser', *WRITES))
    modules = {'sys'}
    imports = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            modules.update(a.asname or a.name for a in node.names if a.name == 'sys')
        elif isinstance(node, ast.ImportFrom) and node.module == 'sys':
            for item in node.names:
                if item.name in STREAMS:
                    imports[item.asname or item.name] = item.name
                    if file != EGRESS and ('stdout' in item.name or file not in DIAGNOSTICS):
                        yield Finding(file, node.lineno, f'direct import of sys.{item.name}', f'use {EGRESS}')
    for node in nodes:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Name) and node.value.id in modules:
            modules.update(t.id for t in node.targets if isinstance(t, ast.Name))
    encoder_calls = 0
    for node in nodes:
        if file != EGRESS and isinstance(node, (ast.Attribute, ast.Call)):
            stream = _stream(node, modules, imports)
            if stream and ('stdout' in stream or file not in DIAGNOSTICS):
                yield Finding(file, node.lineno, f'direct sys.{stream} access', f'use {EGRESS}')
        if not isinstance(node, ast.Call):
            continue
        name = call_name(node.func, aliases)
        if name == ENCODER:
            encoder_calls += 1
            if file != EGRESS or not any(k.arg == 'command' for k in node.keywords):
                yield Finding(file, node.lineno, 'encode_cli_receipt requires egress ownership and explicit command=',
                              f'encode only in {EGRESS} with command=')
        if name == 'print' and file != EGRESS:
            target = next((k.value for k in node.keywords if k.arg == 'file'), None)
            if file not in DIAGNOSTICS or _stream(target, modules, imports) not in {'stderr', '__stderr__'}:
                yield Finding(file, node.lineno, 'print bypasses egress', f'use {EGRESS}')
    if file in ENTRIES:
        yield from _parser_findings(file, nodes, aliases)
    if file == EGRESS:
        if not encoder_calls:
            yield Finding(file, 1, 'missing encode_cli_receipt call', 'route receipt encoding through the contract')
        yield from _port_findings(tree, aliases)


def scan_repository(root: Path) -> list[Finding]:
    issues = []
    contracts = {}
    required = {EGRESS, GRAMMAR, CODEC}
    for layer in LAYERS:
        for path in (root / layer).rglob('*.py'):
            file = path.relative_to(root).as_posix()
            if path.is_symlink():
                continue
            required.discard(file)
            try:
                source = path.read_text(encoding='utf-8')
                if file in {CODEC, GRAMMAR}:
                    contracts[file] = ast.parse(source, filename=file)
                # Avoid parsing modules that only use subprocess stdout/stderr fields.
                if (file == EGRESS or 'print' in source or ENCODER in source
                        or file in ENTRIES and 'ArgumentParser' in source
                        or 'sys' in source and ('stdout' in source or 'stderr' in source)):
                    issues.extend(findings(file, source))
            except (OSError, SyntaxError, UnicodeError) as exc:
                issues.append(Finding(file, getattr(exc, 'lineno', 1) or 1, str(exc), 'repair source'))
    for file in required:
        issues.append(Finding(file, 1, 'missing output contract source', 'restore the required module'))
    if len(contracts) == 2:
        try:
            issues.extend(_contract_findings(contracts[GRAMMAR], contracts[CODEC]))
        except (AttributeError, IndexError, KeyError, TypeError, ValueError, RuntimeError, StopIteration) as exc:
            issues.append(Finding(CODEC, 1, f'cannot resolve receipt declarations: {exc}',
                                  'keep grammar and receipt tables statically inspectable'))
    return sorted(issues, key=lambda issue: (issue.file, issue.line, issue.invariant))


def check(root: Path) -> list[Finding]:
    return scan_repository(root)


def main(argv=None):
    return run_repository_gate('output-ssot', __doc__, check, argv)


if __name__ == '__main__':
    raise SystemExit(main())
