package worktree_occ

import (
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/jsonstrict"
	"encoding/json"
	"os"
	"reflect"
	"testing"
)

func TestOCCPublicationLease(t *testing.T) {
	state := NewState(t.TempDir(), "workspace")
	fixture, err := ReadJSON("../../tests/fixtures/occpublication.json")
	leaseOK(t, err)
	cases := leaseList(fixture["cases"])
	if len(cases) != 9 {
		t.Fatal("missing frozen publication scenarios")
	}
	for _, raw := range cases {
		c := leaseObject(raw)
		got, err := CheckPublication(state, leaseObject(c["run"]))
		if code := leaseText(c["code"]); code != "" {
			if e := leaseCode(t, err, code); e.Message != c["message"] || got != nil {
				t.Errorf("%s: %+v", c["mode"], e)
			}
			continue
		}
		leaseOK(t, err)
		data, err := jsonstrict.Marshal(c["result"])
		leaseOK(t, err)
		var want map[string]worktree.ScopeLease
		leaseOK(t, json.Unmarshal(data, &want))
		if !reflect.DeepEqual(got, want) {
			t.Errorf("%s: got %+v want %+v", c["mode"], got, want)
		}
	}
}

func TestOCCPublicationFailures(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	fixture, err := ReadJSON("../../tests/fixtures/occpublication.json")
	leaseOK(t, err)
	run := leaseObject(leaseObject(leaseList(fixture["cases"])[0])["run"])
	item := leaseObject(leaseObject(run["slices"])["one"])
	if frozenReservationsMatch(nil, nil, nil) {
		t.Fatal("empty journal")
	}
	if frozenReservationsMatch(map[string]worktree.ScopeLease{"s": {}}, map[string]bool{"s": true}, []any{map[string]any{"slice_id": "other"}}) {
		t.Fatal("extra slice")
	}
	if len(publicationParticipants(map[string]any{"slice_heads": map[string]any{"s": 1}}, map[string]any{"s": 0})) != 0 {
		t.Fatal("prior participants")
	}
	run["request"] = map[string]any{}
	_, err = CheckPublication(s, run)
	leaseCode(t, err, "LEASE_REQUIRED")
	_, err = publicationAttempt(run, item, "one")
	leaseCode(t, err, "LEASE_REQUIRED")
	delete(run, "request")
	run["pending_landing"] = map[string]any{}
	run["pending_f3_landing"] = map[string]any{}
	_, err = CheckPublication(s, run)
	leaseCode(t, err, "BAD_STATE_RECORD")
	delete(run, "pending_landing")
	delete(run, "pending_f3_landing")
	item["slice_id"] = "one"
	item["pending_rebase"] = map[string]any{"x": 1}
	item["pending_f3_rebase"] = map[string]any{"x": 1}
	_, err = CheckPublication(s, run)
	leaseCode(t, err, "REBASE_INTERRUPTED")
	delete(item, "pending_rebase")
	delete(item, "pending_f3_rebase")
	leaseOK(t, os.Symlink(s.Common, s.Root))
	run["target_ref"] = "refs/heads/topic--dep-x"
	if _, err := CheckPublication(s, run); err == nil {
		t.Fatal("branch ignored")
	}
	if _, _, err := reservePublication(s, run, item, "one", nil); err == nil {
		t.Fatal("scope branch ignored")
	}
	run["target_ref"] = "refs/heads/topic"
	if _, err := CheckPublication(s, run); err == nil {
		t.Fatal("unreadable leases")
	}
}

func TestOCCPendingRecastValue(t *testing.T) {
	item := map[string]any{"staged_oid": "tip", "pending_rebase": nil}
	for _, tc := range []struct {
		value   any
		publish bool
	}{
		{"in progress", false}, {"", true}, {nil, true}, {0, true}, {false, true}, {true, false},
		{[]any{}, true}, {[]any{"reason"}, false}, {map[string]any{}, true}, {map[string]any{"state": "pending"}, false},
	} {
		item["pending_recast"] = tc.value
		ok, err := Publishable(item)
		if err != nil || ok != tc.publish {
			t.Errorf("pending_recast=%#v got %v,%v", tc.value, ok, err)
		}
	}
}
