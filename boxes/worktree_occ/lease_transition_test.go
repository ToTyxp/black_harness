package worktree_occ

import (
	"math"
	"os"
	"reflect"
	"regexp"
	"testing"

	"bbx-go/contracts/ports/worktree"
)

func TestOCCLeaseTransition(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occleasetransition.json")
	leaseOK(t, err)
	cases := fixture["cases"].([]any)
	if len(cases) != 7 {
		t.Fatal("missing original transition samples")
	}
	for _, raw := range cases {
		c := leaseObject(raw)
		item, attempt := leaseObject(c["input"]), leaseObject(c["attempt"])
		if ResultUnknown(leaseObject(attempt["turn"])) != c["unknown"] {
			t.Fatal("turn uncertainty differs", attempt)
		}
		err := Finish(item, attempt)
		if code, ok := c["error"].(string); ok {
			if e := leaseCode(t, err, code); e.Message != c["message"] {
				t.Fatal(e)
			}
		} else {
			leaseOK(t, err)
			if lease := leaseObject(item["lease"]); lease != nil {
				if ts, ok := lease["updated_ts"].(float64); !ok || ts <= 0 {
					t.Fatal("missing transition time")
				}
				delete(lease, "updated_ts")
			}
		}
		if !reflect.DeepEqual(item, c["after"]) {
			t.Fatalf("got %+v want %+v", item, c["after"])
		}
	}
}

func TestOCCNewLease(t *testing.T) {
	run := map[string]any{"target_ref": "refs/heads/topic", "instance_id": "I", "run_id": "run"}
	allowed := []string{"src/**"}
	item := map[string]any{"slice_id": "one", "generation": 2, "spec": map[string]any{"scope": map[string]any{"allowed": allowed}}}
	pins := []worktree.ReadPin{{Path: "readme", BlobOID: "blob"}}
	row := NewLease(run, item, "request", "attempt", pins)
	lease, err := Projected(row)
	leaseOK(t, err)
	if !regexp.MustCompile("^[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}$").MatchString(lease.LeaseID) || lease.State != "ACTIVE" || lease.CreatedTS != lease.UpdatedTS || lease.JobPID == nil || *lease.JobPID != os.Getpid() || lease.RequestID != "request" || lease.AttemptID != "attempt" || !reflect.DeepEqual(lease.ReadPins, pins) {
		t.Fatalf("bad new lease %+v", lease)
	}
	_, err = RequireOwner(run, item, lease.LeaseID, "ACTIVE")
	leaseOK(t, err)
	allowed[0] = "other"
	pins[0].Path = "changed"
	frozen, err := Projected(row)
	leaseOK(t, err)
	if !reflect.DeepEqual(lease, frozen) {
		t.Fatal("lease aliases live input")
	}
	turn := map[string]any{"pool_instance_id": "pool", "session_id": "thread", "started_attempt_ids": []string{"id"}, "deliverables": math.NaN()}
	item["reservation"] = true
	if err := Finish(item, map[string]any{"turn": turn, "ok": true}); err == nil || row["state"] != "ACTIVE" || row["thread_id"] != "thread" {
		t.Fatal("failed digest published", err, row)
	}
	leaseOK(t, Bind(row, "pool", "thread", "turn"))
	leaseCode(t, Bind(row, "pool", "thread", "other"), "POOL_BINDING_MISMATCH")
	if !ResultUnknown(map[string]any{"pool_exited": true}) || ResultUnknown(map[string]any{"reason": "pool_unavailable"}) {
		t.Fatal("lost host inference")
	}
}
