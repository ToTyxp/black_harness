#!/usr/bin/env python3
"""BBX V9.0 unified control-plane CLI (single-line JSON stdout, exit 0/1)."""

from __future__ import annotations

from argparse import ArgumentParser
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import re
import signal
import subprocess
import sys

_RUNTIME_DIR = Path(__file__).resolve().parent
_PLUGIN_ROOT = _RUNTIME_DIR.parent
for _entry in (str(_PLUGIN_ROOT), str(_RUNTIME_DIR), str(_PLUGIN_ROOT / "scripts")):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import atlas_interfaces
import bbx_adapters
import bbx_delivery
import bbx_git as git
import bbx_ledger as ledger
import bbx_retries
import bbx_review
import bbx_rounds
from bbx_errors import CommandError, failure_payload
from bbx_pool_home import write_private
from bbx_schema import SchemaError, get_workspace_state, set_workspace_autopilot
from guards import defaults
from guards.bbx_cli_spec import build_bbx_parser


class JsonParser(ArgumentParser):
    def error(self, message):
        raise CommandError("arguments", "INVALID_ARGUMENTS", message)


def _atlas(args):
    scopes = tuple(filter(None, re.split(r"[,\s]+", args.scope or "")))
    atlas = atlas_interfaces.inspect_workspace_atlas(
        str(args.repo), scopes=scopes, diagnose=args.diagnose, refresh=args.refresh,
    )
    if not atlas["ok"]:
        return atlas
    result = dict(atlas) if args.as_json else {"markdown": atlas["markdown"]}
    if args.diagnose:
        result["diagnostics"] = atlas["diagnostics"]
    if args.refresh and "refresh_status" in atlas:
        result["refresh_status"] = atlas["refresh_status"]
    if args.out:
        out = Path(args.out).expanduser().resolve()
        content = json.dumps(atlas, ensure_ascii=False, indent=2) + "\n" if args.as_json else atlas["markdown"]
        out.parent.mkdir(parents=True, exist_ok=True)
        write_private(out, content.encode("utf-8"))
        result = {**result, "out": str(out)}
    return result


def _autopilot(args):
    if args.state == "status":
        return get_workspace_state(str(args.repo), persist_migration=False)
    return set_workspace_autopilot(str(args.repo), {"on": True, "off": False, "toggle": None}[args.state])


def _retry_report(args):
    try:
        if args.days is None:
            days = None if args.since is not None else defaults.DEFAULT_RETRY_REPORT_DAYS
        else:
            days = int(args.days)
            if days <= 0:
                raise ValueError
    except ValueError as exc:
        raise CommandError("arguments", "INVALID_ARGUMENTS", "--days must be a positive integer") from exc
    repo = Path(args.repo).expanduser().resolve() if args.repo else None
    try:
        report = bbx_retries.build_retry_report(repo=repo, days=days, since=args.since, until=args.until)
    except ValueError as exc:
        raise CommandError("arguments", "INVALID_ARGUMENTS", str(exc)) from exc
    result = dict(report) if args.as_json else {
        "markdown": bbx_retries.render_retry_report_markdown(report), "totals": report["totals"],
    }
    if args.out:
        out = Path(args.out).expanduser().resolve()
        content = json.dumps(report, ensure_ascii=False, indent=2) + "\n" if args.as_json else result["markdown"]
        out.parent.mkdir(parents=True, exist_ok=True)
        write_private(out, content.encode("utf-8"))
    return result


def _parser():
    return build_bbx_parser(JsonParser, {
        "child-create": lambda args: git.child_create(args.repo, args.branch),
        "batch-init": bbx_rounds._batch_init,
        "run": bbx_rounds._run,
        "reverify": bbx_rounds._reverify,
        "update-spec": bbx_rounds._update_spec,
        "stage": bbx_rounds._stage,
        "recast": bbx_rounds._recast,
        "land-batch": bbx_delivery._land,
        "merge-main": bbx_delivery._merge_main,
        "review": bbx_review._review,
        "atlas": _atlas,
        "autopilot": _autopilot,
        "probe": lambda args: bbx_adapters.probe_backend(args.backend, include_stats=args.stats),
        "status": bbx_rounds._status,
        "gc": lambda args: git.gc_repo(args.repo, apply=args.apply),
        "retry-report": _retry_report,
    }, description=__doc__)


def main(argv: list[str] | None = None) -> int:
    output = StringIO()
    try:
        try:
            with redirect_stdout(output):
                args = _parser().parse_args(argv)
        except SystemExit as exc:
            result = {"ok": True, "help": output.getvalue()} if exc.code == 0 else failure_payload("arguments", "INVALID_ARGUMENTS")
        else:
            with redirect_stdout(sys.stderr):
                result = {"ok": True, **args.handler(args)}
    except SystemExit as exc:
        result = failure_payload("command", "UNEXPECTED_EXIT", str(exc.code))
    except CommandError as exc:
        result = exc.result
    except ledger.LedgerError as exc:
        phase = "lock" if exc.code == "SLICE_LOCK_BUSY" else "ledger"
        result = failure_payload(phase, exc.code, exc.message)
    except SchemaError as exc:
        result = failure_payload("command", exc.code, exc.message)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        result = failure_payload("command", "COMMAND_FAILED", str(exc))
    except KeyboardInterrupt:
        result = failure_payload("command", "INTERRUPTED")
    except Exception as exc:
        result = failure_payload("command", "INTERNAL_ERROR", str(exc))
    result["ok"] = result["ok"] is True
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str))
    return 0 if result["ok"] else 1


def _interrupt(signum, frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _interrupt)
    sys.exit(main())
