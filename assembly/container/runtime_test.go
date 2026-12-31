package container

import (
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"slices"
	"testing"
)

type mergePort struct {
	worktree.WorktreeOccPort
	fail, cleanup error
	ids           []string
	apply         bool
}

func (p *mergePort) MergeMain(repo, branch, verified string, cleanup bool, confirm func(worktree.MergeConfirmation) (bool, error)) (worktree.MergeReceipt, error) {
	if p.fail != nil {
		return worktree.MergeReceipt{}, p.fail
	}
	return worktree.MergeReceipt{InstanceID: "instance"}, nil
}
func (p *mergePort) GC(repo string, apply bool, ids []string) (map[string]any, error) {
	p.ids = ids
	p.apply = apply
	return nil, p.cleanup
}
func TestRuntimeCleanupContract(t *testing.T) {
	var doc struct {
		Cases []struct {
			Kind, Diag, Instance string
			Cleanup              struct {
				Apply bool
				IDs   []string `json:"instance_ids"`
			}
		}
	}
	raw, err := os.ReadFile("../../tests/fixtures/runtime.json")
	if err != nil {
		t.Fatal(err)
	}
	kinds := map[string]error{"NoneType": nil, "RuntimeError": errors.New("secret"), "PermissionError": fs.ErrPermission, "FileNotFoundError": fs.ErrNotExist, "OSError": &fs.PathError{Path: "secret", Err: fs.ErrInvalid}, "BbxError": vocab.NewError("phase", "CODE", "secret")}
	if err := json.Unmarshal(raw, &doc); err != nil || len(doc.Cases) != len(kinds) {
		t.Fatal(err)
	}
	for _, tc := range doc.Cases {
		e, ok := kinds[tc.Kind]
		if !ok {
			t.Fatal(tc.Kind)
		}
		p := &mergePort{cleanup: e}
		log := new(recorder)
		rt := RuntimeContainer{Ledger: log, OCC: p}
		got, err := rt.MergeMain("/repo", "feat/x", "a", true, nil)
		if err != nil || got.InstanceID != tc.Instance || p.apply != tc.Cleanup.Apply || !slices.Equal(p.ids, tc.Cleanup.IDs) || log.wrote.RawDiag != tc.Diag {
			t.Fatalf("%s: %v %v %v %v", tc.Kind, err, got, p, log.wrote)
		}
	}
	p := &mergePort{fail: fs.ErrInvalid}
	rt := RuntimeContainer{OCC: p}
	if _, err := rt.MergeMain("repo", "branch", "sha", true, nil); !errors.Is(err, fs.ErrInvalid) || p.apply {
		t.Fatal(err, p)
	}
	p.fail = nil
	if _, err := rt.MergeMain("repo", "branch", "sha", false, nil); err != nil || p.apply {
		t.Fatal(err, p)
	}
}
