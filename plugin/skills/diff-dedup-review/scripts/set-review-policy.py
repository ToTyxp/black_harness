#!/usr/bin/env python3
"""Monotonically tighten review policy under exclusive .policy.lock (serialized with promote-candidate.sh)."""

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import subprocess
import sys

HEX40 = re.compile(r"^[0-9a-f]{40}$")


def ensure_hex40(val: str, name: str):
    if not HEX40.match(val):
        sys.stderr.write(f"Error: {name} must be a 40-char commit SHA, got '{val}'\n")
        sys.exit(64)


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_cand = sub.add_parser("require-candidate-dual-judge")
    p_cand.add_argument("--repo", required=True)
    p_cand.add_argument("--target-sha", required=True, help="K_sha or C_sha")
    p_cand.add_argument("--reason", default="milestone-or-user-spot-check")

    p_mod = sub.add_parser("escalate-module")
    p_mod.add_argument("--repo", required=True)
    p_mod.add_argument("--k-sha", required=True)
    p_mod.add_argument("--module-id", required=True)

    args = parser.parse_args()
    repo_real = os.path.realpath(args.repo)
    common_raw = subprocess.check_output(["git", "-C", repo_real, "rev-parse", "--git-common-dir"], text=True).strip()
    git_dir = os.path.realpath(os.path.join(repo_real, common_raw))
    receipts_root = os.path.join(git_dir, "gate-receipts")
    os.makedirs(receipts_root, exist_ok=True)
    lock_fd = os.open(os.path.join(receipts_root, ".policy.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    now = dt.datetime.now(dt.timezone.utc).isoformat()

    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        if args.cmd == "require-candidate-dual-judge":
            ensure_hex40(args.target_sha, "target-sha")
            out_dir = os.path.join(receipts_root, "policy")
            os.makedirs(out_dir, exist_ok=True)
            path = os.path.join(out_dir, f"candidate_dual_judge_{args.target_sha}.json")
            payload = {
                "schema_version": 2,
                "target_sha": args.target_sha,
                "require_candidate_dual_judge": True,
                "reason": args.reason,
                "recorded_at": now,
            }
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            print(path)

        elif args.cmd == "escalate-module":
            ensure_hex40(args.k_sha, "k-sha")
            out_dir = os.path.join(receipts_root, "escalations")
            os.makedirs(out_dir, exist_ok=True)
            path = os.path.join(out_dir, f"{args.k_sha}__{args.module_id}.json")
            payload = {
                "schema_version": 2,
                "k_sha": args.k_sha,
                "module_id": args.module_id,
                "escalated_to": "astra",
                "required_policy": "dual-judge",
                "recorded_at": now,
            }
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            print(path)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


if __name__ == "__main__":
    main()
