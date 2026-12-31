package worktree_occ

import (
	"encoding/json"
	"errors"
	"math"
	"os"
	"reflect"
	"syscall"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/jsonstrict"
)

func TestOCCLeaseProjection(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occleaseprojection.json")
	leaseOK(t, err)
	cases := fixture["cases"].([]any)
	if len(cases) != 6 {
		t.Fatal("missing projection fixtures")
	}
	for _, raw := range cases {
		c := raw.(map[string]any)
		row := c["input"].(map[string]any)
		pid := row["job_pid"]
		if IsValidPID(pid) != c["valid"] || HostExited(pid) != c["exited"] {
			t.Fatalf("unsafe pid decision %v", pid)
		}
		got, err := Projected(row)
		leaseOK(t, err)
		var want worktree.ScopeLease
		raw, err := jsonstrict.Marshal(c["projected"])
		leaseOK(t, err)
		leaseOK(t, json.Unmarshal(raw, &want))
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("got %+v want %+v", got, want)
		}
		got.WriteScope[0] = "mutated"
		if row["write_scope"].([]any)[0] != "src/**" || (got.Detail == "JOB_HOST_LOST" && row["state"] != "ACTIVE") {
			t.Fatal("projection mutated durable authority")
		}
	}
}

func TestOCCProbeHost(t *testing.T) {
	pid := os.Getpid()
	if !IsValidPID(pid) || HostExited(pid) || IsValidPID(true) || IsValidPID(float64(pid)) {
		t.Fatal("bad pid check")
	}
	row := map[string]any{"job_pid": pid, "state": "ACTIVE"}
	active, err := Projected(row)
	leaseOK(t, err)
	if active.State != worktree.LeaseActive {
		t.Fatalf("live process marked %s", active.State)
	}
	for _, tc := range []struct {
		err   error
		state worktree.LeaseState
	}{{syscall.EPERM, worktree.LeaseActive}, {syscall.ESRCH, worktree.LeaseUnknown}, {syscall.EIO, ""}} {
		got, err := projectLease(row, func(n int, sig syscall.Signal) error {
			if pid != n || sig != 0 {
				t.Fatal(n, sig)
			}
			return tc.err
		})
		if got.State != tc.state || (tc.err == syscall.EIO) != errors.Is(err, syscall.EIO) {
			t.Fatalf("probe %v: %+v, %v", tc.err, got, err)
		}
	}
	if _, err := Projected(map[string]any{"unknown": 0}); err == nil {
		t.Fatal("unrecognized field")
	}
}

func TestOCCRecordConversions(t *testing.T) {
	row, err := RecordMap(worktree.TicketBinding{RequestID: "r", LeaseID: "L", Generation: 1, InstanceID: "I", RunID: "one", SliceID: "two", AttemptID: "A"})
	leaseOK(t, err)
	if row["lease_id"] != "L" || row["generation"] != 1 || len(row) != 10 {
		t.Fatal(row)
	}
	full := LeaseBinding(row)
	row["other"] = "excluded"
	if extra := LeaseBinding(row); !reflect.DeepEqual(extra, full) || len(extra) != 10 {
		t.Fatal(extra)
	}
	for _, bad := range []any{math.NaN(), json.RawMessage("{\"a\":0,\"a\":1}"), []int{4}} {
		if _, err := RecordMap(bad); err == nil {
			t.Errorf("accepted %v", bad)
		}
	}
	if err := DecodeRecord(map[string]any{"x": math.Inf(-1)}, &worktree.ScopeLease{}); err == nil {
		t.Fatal("invalid record decoded")
	}
}
