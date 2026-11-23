#!/usr/bin/env python3
"""BBX V9.0 unified control-plane CLI (single-line JSON stdout, exit 0/1).

Subcommands:
  child-create <repo> <branch>
  batch-init   <repo> --branch <feat/*> --goal <str> [--run-id <id>] (--slices <json_or_-> | --slices-file <path>)
  run          <repo> <run_id> <slice_id> [--backend codex] [--tier sol|astra] [--auto-stage]
               [--continue] [--note <str>] [--findings <json_or_->] [--expect-round <rN>]
  update-spec  <repo> <run_id> <slice_id> --patch <json_or_->
  stage        <repo> <run_id> <slice_id> [--cleanup]
  recast       <repo> <run_id> <slice_id> [--reason <str>]
  land-batch   <repo> <run_id> [--cleanup]
  merge-main   <repo> <branch> <verified_sha> [--cleanup]
  review       <repo> --prompt <file> [--out <file>] [--mode reviewer|plan-audit]
               [--effort low|medium|high|xhigh|max] [--session <sid>] [--backend codex]
  probe        [--backend codex] [--stats]
  status       <repo> [run_id]
  gc           <repo> [--apply]
"""

from __future__ import annotations

import json
import sys


def main(argv: list[str] | None = None) -> int:
    print(json.dumps({"ok": False, "error": "NOT_IMPLEMENTED"}))
    return 1


if __name__ == "__main__":
    sys.exit(main())
