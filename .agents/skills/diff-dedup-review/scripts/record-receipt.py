#!/usr/bin/env python3
"""Record and validate structured gate receipts (module review & human confirmation)."""

import argparse
import datetime as dt
import json
import os
import re
import sys

HEX40 = re.compile(r"^[0-9a-f]{40}$")


def ensure_hex40(val: str, label: str):
    if not HEX40.match(val):
        sys.stderr.write(f"Error: {label} must be an immutable 40-char commit SHA, got '{val}'\n")
        sys.exit(64)


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="kind", required=True)

    p_rev = sub.add_parser("review")
    p_rev.add_argument("--repo", required=True)
    p_rev.add_argument("--module-id", required=True)
    p_rev.add_argument("--k-sha", required=True)
    p_rev.add_argument("--module-sha", required=True)
    p_rev.add_argument("--verdict", choices=["PASS", "REJECT"], required=True)
    p_rev.add_argument("--astra-summary", required=True)
    p_rev.add_argument("--carbon-summary", required=True)

    p_hum = sub.add_parser("human")
    p_hum.add_argument("--repo", required=True)
    p_hum.add_argument("--candidate-sha", required=True)
    p_hum.add_argument("--b0-sha", required=True)
    p_hum.add_argument("--approved", choices=["true", "false"], required=True)
    p_hum.add_argument("--note", default="")

    args = parser.parse_args()
    git_dir = os.path.join(os.path.realpath(args.repo), ".git")
    now = dt.datetime.now(dt.timezone.utc).isoformat()

    if args.kind == "review":
        ensure_hex40(args.k_sha, "k-sha")
        ensure_hex40(args.module_sha, "module-sha")
        out_dir = os.path.join(git_dir, "gate-receipts", "reviews")
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, f"{args.module_sha}.json")
        payload = {
            "module_id": args.module_id,
            "k_sha": args.k_sha,
            "module_sha": args.module_sha,
            "verdict": args.verdict,
            "judges": {
                "astra_xhigh": args.astra_summary,
                "carbon_high": args.carbon_summary,
            },
            "recorded_at": now,
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(path)

    elif args.kind == "human":
        ensure_hex40(args.candidate_sha, "candidate-sha")
        ensure_hex40(args.b0_sha, "b0-sha")
        out_dir = os.path.join(git_dir, "gate-receipts", "candidates")
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, f"{args.candidate_sha}.human.json")
        payload = {
            "candidate_sha": args.candidate_sha,
            "b0_sha": args.b0_sha,
            "approved": args.approved == "true",
            "note": args.note,
            "recorded_at": now,
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(path)


if __name__ == "__main__":
    main()
