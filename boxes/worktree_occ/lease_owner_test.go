package worktree_occ

import (
	"maps"
	"reflect"
	"testing"
)

func TestOCCLeaseOwner(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occleaseowner.json")
	leaseOK(t, err)
	cases := fixture["cases"].([]any)
	if len(cases) != 5 {
		t.Fatal("missing original recovery samples")
	}
	for _, raw := range cases {
		c := raw.(map[string]any)
		run, item := c["run"].(map[string]any), c["item"].(map[string]any)
		err := PrepareManual(run, item)
		if code, ok := c["error"].(string); ok {
			leaseCode(t, err, code)
		} else {
			leaseOK(t, err)
		}
		if !reflect.DeepEqual(item, c["after"]) || UnstartedRecovery(item) != c["unstarted"] {
			t.Fatalf("recovery diverged: %+v", item)
		}
	}
}

func TestOCCTicketBinding(t *testing.T) {
	row := map[string]any{"request_id": "request", "lease_id": "L", "instance_id": "I", "run_id": "r", "slice_id": "s", "generation": 2, "attempt_id": "A", "branch": "topic", "state": "ESCALATED", "write_scope": []string{"x"}}
	binding := LeaseBinding(row)
	ticket := maps.Clone(binding)
	ticket["binding"] = binding
	request := map[string]any{"request_id": "request", "receipt": map[string]any{"tickets": []any{map[string]any{"lease_id": "other"}, ticket}}}
	run := map[string]any{"target_ref": "refs/heads/topic", "run_id": "r", "instance_id": "I", "request": request}
	item := map[string]any{"slice_id": "s", "generation": 2, "lease": row, "spec": map[string]any{"scope": map[string]any{"allowed": []any{"x"}}}, "reservation": true, "ready": true}
	verify := func() error {
		_, err := RequireOwner(run, item, "L", "ESCALATED")
		return err
	}
	leaseOK(t, verify())
	for _, entry := range []struct {
		row   map[string]any
		key   string
		wrong any
	}{
		{request, "request_id", "other"}, {row, "generation", nil}, {row, "write_scope", nil}, {row, "write_scope", []any{true}},
		{ticket, "lease_id", "other"}, {ticket, "attempt_id", "other"}, {binding, "generation", 1}, {binding, "request_id", "other"},
	} {
		old := entry.row[entry.key]
		entry.row[entry.key] = entry.wrong
		leaseCode(t, verify(), "LEASE_MISMATCH")
		leaseCode(t, PrepareManual(run, item), "LEASE_MISMATCH")
		if _, ok := item["recovery"]; ok {
			t.Fatal("retired invalid lease")
		}
		entry.row[entry.key] = old
	}
	leaseOK(t, PrepareManual(run, item))
	if _, ok := item["retired_workspace"]; ok {
		t.Fatal("retired nonphysical workspace")
	}
	if request["request_id"] != "request" || binding["lease_id"] != "L" {
		t.Fatal("changed immutable ticket")
	}
	item["host_released"] = true
	item["recovery"].(map[string]any)["turn_id"] = "started"
	if UnstartedRecovery(item) {
		t.Fatal("lost started turn")
	}
}

func TestOCCPublication(t *testing.T) {
	item := map[string]any{"ready": true}
	run := map[string]any{"run_id": "run", "slices": map[string]any{"s": item}}
	leaseOK(t, RequireManualPublication(run))
	run["request"] = map[string]any{}
	leaseCode(t, PrepareManual(run, item), "LEASE_REQUIRED")
	leaseCode(t, RequireManualPublication(run), "LEASE_REQUIRED")
	item["recovery"] = map[string]any{}
	item["lease"] = map[string]any{"state": "ACTIVE"}
	leaseCode(t, RequireManualPublication(run), "LEASE_REQUIRED")
	delete(item, "lease")
	leaseOK(t, RequireManualPublication(run))
	item["workspace_generation"] = 7
	leaseOK(t, PrepareManual(run, item))
	if item["retired_workspace"].(map[string]any)["generation"] != 7 {
		t.Fatal(item)
	}
	run["pending_f3_landing"] = map[string]any{"mode": "absorb_group"}
	leaseCode(t, RequireManualPublication(run), "LEASE_REQUIRED")
	run["pending_landing"] = map[string]any{}
	leaseCode(t, RequireManualPublication(run), "BAD_STATE_RECORD")
}
