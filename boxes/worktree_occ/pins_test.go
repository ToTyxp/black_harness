package worktree_occ

import (
	"encoding/json"
	"errors"
	"os"
	"slices"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func TestOCCPinsContract(t *testing.T) {
	var f struct {
		Baseline string
		Cases    []struct {
			Input []any
			Base  string
			Pins  []worktree.ReadPin
			Diff  struct {
				Stat  string   `json:"diff_stat"`
				Paths []string `json:"changed_files"`
			}
		}
	}
	data, err := os.ReadFile("../../tests/fixtures/occ_pins.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	if f.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(f.Cases) == 0 {
		t.Fatal("missing pin fixture")
	}
	repo := gitTestRepo(t)
	gitTestCommit(t, repo, "file", "a\n")
	gitTestWrite(t, repo, "file", "a\nb\n")
	gitTestLine(t, repo, "add", "file")
	gitTestCommit(t, repo, "[id].ts", "b\n")
	gitTestWrite(t, repo, "file", "working edit")
	for _, c := range f.Cases {
		for _, inputs := range []any{c.Input, c.Pins} {
			got, err := ReadPins(repo, "HEAD", inputs)
			if err != nil || !slices.Equal(got, c.Pins) {
				t.Errorf("read pins: %v, %v", got, err)
			}
		}
		diff, err := DiffSummary(repo, c.Base, "HEAD")
		if err != nil || diff["diff_stat"] != c.Diff.Stat || !slices.Equal(diff["changed_files"].([]string), c.Diff.Paths) {
			t.Errorf("diff: %v %v", diff, err)
		}
	}
	for _, tc := range []struct {
		inputs any
		code   string
	}{
		{nil, "INVALID_READ_PIN"}, {[]any{false}, "INVALID_READ_PIN"}, {[]any{map[string]any{"path": "file", "blob_oid": nil}}, "INVALID_READ_PIN"},
		{[]string{"../outside"}, "INVALID_READ_PIN"}, {[]string{"no-file"}, "API_PIN_DRIFT"}, {[]worktree.ReadPin{{Path: "file", BlobOID: "drift"}}, "API_PIN_DRIFT"},
	} {
		_, err := ReadPins(repo, "HEAD", tc.inputs)
		var failure *vocab.BbxError
		if !errors.As(err, &failure) || failure.Code != tc.code {
			t.Errorf("bad pins: %v expected %s", err, tc.code)
		}
	}
	if _, err := ReadPins(repo, "bad", []string{"file"}); err == nil {
		t.Fatal("missing tree")
	}
	if _, err := DiffSummary(repo, "bad", "HEAD"); err == nil {
		t.Fatal("missing base")
	}
}
