package worktree_occ

import (
	"encoding/json"
	"errors"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func TestOCCMergeReceiptContract(t *testing.T) {
	var f struct {
		Baseline string
		Cases    []struct {
			Record    json.RawMessage
			Key, Path string
			Child     worktree.MergedChildRecord
			Timing    worktree.MergeTiming
		}
	}
	raw, err := os.ReadFile("../../tests/fixtures/occ_receipt.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatal(err)
	}
	if f.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(f.Cases) == 0 {
		t.Fatal("missing frozen merge journal")
	}
	for _, c := range f.Cases {
		dir := t.TempDir()
		path := filepath.Join(dir, c.Path)
		if err := os.WriteFile(path, c.Record, 0600); err != nil {
			t.Fatal(err)
		}
		row, err := ReadMerge(path)
		if err != nil {
			t.Fatal(err)
		}
		receipt, err := MergeReceipt(path, row)
		if err != nil || !reflect.DeepEqual(receipt.MergedChild, &c.Child) || !reflect.DeepEqual(receipt.Timing, &c.Timing) || receipt.MergeRecord != path {
			t.Fatalf("receipt=%+v err=%v row=%#v", receipt, err, row)
		}
		target, verified := string(receipt.TargetRef), string(receipt.VerifiedSHA)
		if QualifiedMergeKey(target, receipt.InstanceID, verified) != c.Key {
			t.Fatal("wrong merge key")
		}
		if err := WriteJSON(filepath.Join(dir, "unrelated.json"), row); err != nil {
			t.Fatal(err)
		}
		for _, tc := range []struct {
			branch, verified string
			matches          int
		}{{target, "", 1}, {target, verified, 1}, {target, verified[:2], 0}, {"other", "", 0}} {
			got, err := MergeReceipts(dir, tc.branch, tc.verified)
			if err != nil || len(got) != tc.matches || len(got) > 0 && !reflect.DeepEqual(got[0], receipt) {
				t.Fatalf("permanent evidence: %+v %v", got, err)
			}
		}
		for key, value := range map[string]any{"merged_child": nil, "timing": map[string]any{}, "run_ids": []any{1}, "main_before": nil} {
			bad := maps.Clone(row)
			bad[key] = value
			if _, err := MergeReceipt(path, bad); err == nil {
				t.Errorf("accepted bad %s", key)
			}
		}
		row["verified_sha"] = "invalid"
		if err := WriteJSON(path, row); err != nil {
			t.Fatal(err)
		}
		if _, err := MergeReceipts(dir, target, ""); err == nil {
			t.Fatal("invalid object ID")
		}
	}
}

func TestMergeReceiptFailures(t *testing.T) {
	for key, v := range map[string]any{"parent_instance_id": "gone", "parent_contract_version": 1, "parent_plan_sha256": nil, "review_passed": true, "review_out_path": "old"} {
		row := map[string]any{key: v}
		if !stripRetired(row, true) || len(row) != 0 {
			t.Fatalf("did not retire %s", key)
		}
		if stripRetired(map[string]any{key: []any{}}, true) {
			t.Fatalf("accepted malformed %s", key)
		}
	}
	dir := t.TempDir()
	path := filepath.Join(dir, "journal.json")
	if row, err := ReadMerge(path); err != nil || row != nil {
		t.Fatalf("missing record: %v %v", row, err)
	}
	if err := WriteJSON(path, map[string]any{"target_ref": "main", "merged_child": map[string]any{}}); err != nil {
		t.Fatal(err)
	}
	_, err := ReadMerge(path)
	var bad *vocab.BbxError
	if !errors.As(err, &bad) || bad.Code != "BAD_BRANCH_SNAPSHOT" {
		t.Fatalf("invalid child: %v", err)
	}
	if _, err := MergeReceipts(dir, "main", ""); err == nil {
		t.Fatal("missing fields")
	}
	if err := os.WriteFile(path, []byte("bad"), 0600); err != nil {
		t.Fatal(err)
	}
	for _, root := range []string{dir, path, filepath.Join(dir, strings.Repeat("x", 300))} {
		if _, err := MergeReceipts(root, "main", ""); err == nil {
			t.Fatalf("ignored bad storage root %s", root)
		}
	}
}
