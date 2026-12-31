package worktree_occ

import (
	"crypto/rand"
	"encoding/hex"
	"maps"
	"os"
	"slices"
	"time"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func UUID4Hex() string {
	var b [16]byte
	rand.Read(b[:])
	b[6] = b[6]&0x0f | 0x40
	b[8] = b[8]&0x3f | 0x80
	return hex.EncodeToString(b[:])
}

func leaseTime() float64 { return float64(time.Now().UnixNano()) / 1e9 }

// NewLease binds an attempt to the current slice generation and job host.
func NewLease(run, item map[string]any, requestID, attemptID string, pins []worktree.ReadPin) map[string]any {
	now := leaseTime()
	scope := leaseObject(leaseObject(item["spec"])["scope"])
	readPins := make([]any, len(pins))
	for i, pin := range pins {
		readPins[i] = map[string]any{"path": pin.Path, "blob_oid": pin.BlobOID}
	}
	row := map[string]any{
		"lease_id": UUID4Hex(), "request_id": requestID, "branch": vocab.ShortBranchName(leaseText(run["target_ref"])),
		"instance_id": run["instance_id"], "run_id": run["run_id"], "slice_id": item["slice_id"], "generation": item["generation"],
		"state": "ACTIVE", "write_scope": slices.Clone(leaseScope(scope["allowed"])), "read_pins": readPins, "attempt_id": attemptID,
		"created_ts": now, "updated_ts": now, "candidate_oid": nil, "manifest_sha256": nil, "job_pid": os.Getpid(),
		"pool_instance_id": nil, "thread_id": nil, "turn_id": nil, "detail": "",
	}
	item["lease"] = row
	return row
}

func Transition(row map[string]any, state, detail string, fields map[string]any) {
	maps.Copy(row, fields)
	row["state"], row["detail"], row["updated_ts"] = state, detail, leaseTime()
}

func Bind(row map[string]any, pool, thread, turn string) error {
	for _, field := range []struct{ name, value string }{{"pool_instance_id", pool}, {"thread_id", thread}, {"turn_id", turn}} {
		if field.value == "" {
			continue
		}
		if current := leaseText(row[field.name]); current != "" && current != field.value {
			return vocab.NewError("lease", "POOL_BINDING_MISMATCH", field.name)
		}
		row[field.name] = field.value
	}
	return nil
}

func hasStartedAttempts(record map[string]any) bool {
	return len(leaseScope(record["started_attempt_ids"])) != 0
}

func ResultUnknown(turn map[string]any) bool {
	return turn["stop_unconfirmed"] == true || turn["start_unknown"] == true || turn["pool_exited"] == true ||
		turn["reason"] == "pool_unavailable" && hasStartedAttempts(leaseObject(turn["metrics"]))
}

// Opening a thread does not alone prove that a turn started. A lost reply
// retains the lease even when the worker reported success.
func Finish(item, attempt map[string]any) error {
	row, turn := leaseObject(item["lease"]), leaseObject(attempt["turn"])
	thread := ""
	if leaseText(turn["turn_id"]) != "" || hasStartedAttempts(turn) {
		thread = leaseText(turn["session_id"])
	}
	if err := Bind(row, leaseText(turn["pool_instance_id"]), thread, leaseText(turn["turn_id"])); err != nil {
		return err
	}
	reason := leaseText(attempt["reason"])
	switch {
	case ResultUnknown(turn):
		Transition(row, "UNKNOWN", reason, nil)
	case !leaseHas(item, "reservation"):
		delete(item, "lease")
	case attempt["ok"] == true:
		digest, err := Digest(turn["deliverables"])
		if err != nil {
			return err
		}
		Transition(row, "SUBMITTED", "", map[string]any{"candidate_oid": attempt["pinned_oid"], "manifest_sha256": digest})
	default:
		Transition(row, "ESCALATED", reason, nil)
	}
	return nil
}
