package worktree_occ

import (
	"reflect"
	"testing"
)

func campExample(t *testing.T) map[string]any {
	t.Helper()
	f, err := ReadJSON("../../tests/fixtures/occcampreceipt.json")
	leaseOK(t, err)
	return leaseObject(leaseObject(leaseList(f["cases"])[0])["input"])
}

func TestOCCCampReceipt(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occcampreceipt.json")
	leaseOK(t, err)
	cases := leaseList(fixture["cases"])
	if len(cases) != 7 {
		t.Fatal("incomplete receipt examples")
	}
	for _, raw := range cases {
		c := leaseObject(raw)
		got, err := replayReceipt(leaseObject(c["input"]), "R")
		if code := leaseText(c["error"]); code != "" {
			if e := leaseCode(t, err, code); e.Message != c["message"] || e.Phase != "submit" {
				t.Fatal(e)
			}
			continue
		}
		leaseOK(t, err)
		actual, err := RecordMap(got)
		leaseOK(t, err)
		if !reflect.DeepEqual(actual, c["result"]) {
			t.Fatalf("got %+v want %+v", actual, c["result"])
		}
	}
}

func TestOCCRejectedReceipts(t *testing.T) {
	for _, key := range []string{"replayed", "lease_index_warning", "unknown"} {
		run := campExample(t)
		leaseObject(leaseObject(run["request"])["receipt"])[key] = true
		_, err := replayReceipt(run, "R")
		leaseCode(t, err, "INVALID_JOB_RECEIPT")
	}
	run := campExample(t)
	run["run_id"] = "other"
	_, err := replayReceipt(run, "R")
	leaseCode(t, err, "INVALID_JOB_RECEIPT")
}

func TestOCCReceiptDefaultOK(t *testing.T) {
	run := campExample(t)
	receipt := leaseObject(leaseObject(run["request"])["receipt"])
	delete(receipt, "ok")
	got, err := replayReceipt(run, "R")
	if err != nil || !got.OK || !got.Replayed || leaseHas(receipt, "ok") {
		t.Fatalf("missing default: %+v %v", got, err)
	}
	for _, bad := range []any{nil, false, 1} {
		receipt["ok"] = bad
		_, err := replayReceipt(run, "R")
		leaseCode(t, err, "INVALID_JOB_RECEIPT")
	}
}
