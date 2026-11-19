#!/usr/bin/env python3
"""Record structured candidate dual-judge receipts and human pre-promotion receipts."""

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys

HEX40 = re.compile(r"^[0-9a-f]{40}$")


def ensure_hex40(val: str, label: str):
    if not HEX40.match(val):
        sys.stderr.write(f"Error: {label} must be an immutable 40-char commit SHA, got '{val}'\n")
        sys.exit(64)


def load_judge_json(path: str, expected_key: str, expected_sha: str, seat_name: str) -> dict:
    if not os.path.isfile(path):
        sys.stderr.write(f"RECEIPT_REJECT: Missing {seat_name} JSON file: {path}\n")
        sys.exit(65)
    try:
        data = json.load(open(path, encoding="utf-8"))
    except Exception as exc:
        sys.stderr.write(f"RECEIPT_REJECT: Invalid JSON in {seat_name} ({path}): {exc}\n")
        sys.exit(65)
    if data.get("seat") != seat_name:
        sys.stderr.write(
            f"RECEIPT_REJECT: {seat_name} requires explicit 'seat': {seat_name!r}, got {data.get('seat')!r}\n"
        )
        sys.exit(66)
    if data.get(expected_key) != expected_sha:
        sys.stderr.write(
            f"RECEIPT_REJECT: {seat_name} SHA mismatch: expected {expected_key}={expected_sha}, got {data.get(expected_key)!r}\n"
        )
        sys.exit(66)
    if data.get("verdict") != "PASS":
        sys.stderr.write(f"RECEIPT_REJECT: {seat_name} verdict is not PASS: {data.get('verdict')!r}\n")
        sys.exit(67)
    return data


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="kind", required=True)

    p_crev = sub.add_parser("candidate-review")
    p_crev.add_argument("--repo", required=True)
    p_crev.add_argument("--candidate-sha", required=True)
    p_crev.add_argument("--b0-sha", required=True)
    p_crev.add_argument("--astra-json", required=True)
    p_crev.add_argument("--carbon-json", required=True)

    p_hum = sub.add_parser("human")
    p_hum.add_argument("--repo", required=True)
    p_hum.add_argument("--candidate-sha", required=True)
    p_hum.add_argument("--b0-sha", required=True)
    p_hum.add_argument("--approved", choices=["true", "false"], required=True)
    p_hum.add_argument("--note", default="")

    args = parser.parse_args()
    repo_real = os.path.realpath(args.repo)
    common_raw = subprocess.check_output(["git", "-C", repo_real, "rev-parse", "--git-common-dir"], text=True).strip()
    git_dir = os.path.realpath(os.path.join(repo_real, common_raw))
    out_dir = os.path.join(git_dir, "gate-receipts", "candidates")
    os.makedirs(out_dir, exist_ok=True)
    now = dt.datetime.now(dt.timezone.utc).isoformat()

    if args.kind == "candidate-review":
        ensure_hex40(args.candidate_sha, "candidate-sha")
        ensure_hex40(args.b0_sha, "b0-sha")
        if os.path.realpath(args.astra_json) == os.path.realpath(args.carbon_json):
            sys.stderr.write("RECEIPT_REJECT: astra-json and carbon-json cannot point to the same file!\n")
            sys.exit(68)
        astra = load_judge_json(args.astra_json, "candidate_sha", args.candidate_sha, "astra_xhigh")
        carbon = load_judge_json(args.carbon_json, "candidate_sha", args.candidate_sha, "carbon_high")
        if hashlib.sha256(open(args.astra_json, "rb").read()).hexdigest() == hashlib.sha256(open(args.carbon_json, "rb").read()).hexdigest():
            sys.stderr.write("RECEIPT_REJECT: astra-json and carbon-json have identical byte content!\n")
            sys.exit(68)
        path = os.path.join(out_dir, f"{args.candidate_sha}.dual-judge.json")
        payload = {
            "schema_version": 2,
            "candidate_sha": args.candidate_sha,
            "b0_sha": args.b0_sha,
            "verdict": "PASS",
            "seats": {
                "astra_xhigh": {"verdict": "PASS", "summary": astra.get("summary", "")},
                "carbon_high": {"verdict": "PASS", "summary": carbon.get("summary", "")},
            },
            "recorded_at": now,
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(path)

    elif args.kind == "human":
        ensure_hex40(args.candidate_sha, "candidate-sha")
        ensure_hex40(args.b0_sha, "b0-sha")
        path = os.path.join(out_dir, f"{args.candidate_sha}.human.json")
        payload = {
            "schema_version": 2,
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
