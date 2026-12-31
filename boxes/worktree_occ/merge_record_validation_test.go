package worktree_occ

import (
	"bytes"
	"errors"
	"maps"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func TestRejectDamagedMergeRecord(t *testing.T) {
	repo, state, j := journalScenario(t)
	target := j.Record["target_ref"].(string)
	verified := j.Record["verified_sha"].(string)
	id := j.Record["instance_id"].(string)
	snap := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(target), id)
	if err := SaveBranchSnapshot(state, snap, SaveSnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	journalGit(t, repo, "update-ref", target, verified)
	dir := filepath.Dir(j.Path)
	type damage struct {
		name, field string
		value       any
	}
	for _, tc := range []damage{
		{"missing_after", "main_after", nil}, {"numeric_after", "main_after", 7}, {"empty_after", "main_after", ""},
		{"missing_before", "main_before", nil}, {"array_before", "main_before", []any{}}, {"empty_before", "main_before", ""},
		{"missing_verified", "verified_sha", nil}, {"bad_instance", "instance_id", false}, {"empty_target", "target_ref", ""},
	} {
		for _, kind := range []string{"receipt", "pending"} {
			t.Run(kind+"_"+tc.name, func(t *testing.T) {
				path := filepath.Join(dir, verified+".json")
				if kind == "pending" {
					path = filepath.Join(dir, "."+verified+".pending")
				}
				bad := maps.Clone(j.Record)
				bad[tc.field] = tc.value
				if tc.value == nil {
					delete(bad, tc.field)
				}
				marker(t, path, bad)
				before, err := os.ReadFile(path)
				if err != nil {
					t.Fatal(err)
				}
				_, err = Merge(repo, state, target, verified, true, nil)
				var failure *vocab.BbxError
				if !errors.As(err, &failure) || failure.Phase != "merge" || failure.Code != "MERGE_RECORD_CONFLICT" || failure.Message != verified {
					t.Fatalf("damaged %s %s: %#v", kind, tc.field, err)
				}
				after, err := os.ReadFile(path)
				if err != nil || !bytes.Equal(before, after) {
					t.Fatalf("evidence changed: %q %v", after, err)
				}
				if err := os.Remove(path); err != nil {
					t.Fatal(err)
				}
			})
		}
	}
	if tip, err := RefOID(repo, target); err != nil || tip != verified {
		t.Fatalf("child moved: %q %v", tip, err)
	}
	if tip, err := Head(repo); err != nil || tip != verified {
		t.Fatalf("main moved: %q %v", tip, err)
	}
	current, err := LoadBranchSnapshot(state, target)
	if err != nil || current == nil || current.MergedVerifiedSHA != nil {
		t.Fatalf("child sealed on rejected merge: %v %v", current, err)
	}
}
