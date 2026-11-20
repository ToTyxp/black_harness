# Sourced by codex-bridge.sh for legacy escalation receipts.
record_astra_escalation_external() {
  WT_META_JSON="$1"
  python3 -B - "$WT_META_JSON" <<'PY'
import datetime as dt, fcntl, json, os, sys

meta = json.loads(sys.argv[1])
common_git = meta.get("common_git") or ""
k_sha = meta.get("k_sha") or ""
mod_id = meta.get("module_id") or ""
if common_git and os.path.isdir(common_git) and k_sha and mod_id:
    receipts_root = os.path.join(common_git, "gate-receipts")
    os.makedirs(receipts_root, exist_ok=True)
    lock_fd = os.open(os.path.join(receipts_root, ".policy.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        esc_dir = os.path.join(receipts_root, "escalations")
        os.makedirs(esc_dir, exist_ok=True)
        out = os.path.join(esc_dir, f"{k_sha}__{mod_id}.json")
        with open(out, "w", encoding="utf-8") as f:
            json.dump({
                "schema_version": 2,
                "k_sha": k_sha,
                "module_id": mod_id,
                "escalated_to": "astra",
                "required_policy": "dual-judge",
                "recorded_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            }, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
PY
}
