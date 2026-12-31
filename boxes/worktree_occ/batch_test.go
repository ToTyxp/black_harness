package worktree_occ

import (
	"errors"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func batchExample(t *testing.T) (worktree.BatchInitOptions, map[string]any) {
	t.Helper()
	f, err := ReadJSON("../../tests/fixtures/occbatch.json")
	stateMust(t, err)
	row := rowMap(f["cases"].([]any)[0])
	request := rowMap(row["request"])
	id := request["run_id"].(string)
	opts := worktree.BatchInitOptions{RunID: &id, Branch: request["branch"].(string)}
	for _, raw := range request["slices"].([]any) {
		opts.Slices = append(opts.Slices, rowMap(raw))
	}
	return opts, row
}

func TestOCCBatchContract(t *testing.T) {
	e, repo := engineRepo(t)
	opts, sample := batchExample(t)
	receipt, err := e.BatchInit(repo, opts)
	stateMust(t, err)
	replay, err := e.BatchInit(repo, opts)
	stateMust(t, err)
	if reflect.DeepEqual(receipt, replay) != sample["replay_equal"] {
		t.Fatal("replay difference")
	}
	_, s, err := e.repository(repo)
	stateMust(t, err)
	head, err := Head(repo)
	stateMust(t, err)
	snap, err := e.ActiveBranch(repo, "task")
	stateMust(t, err)
	got := rowMap(receipt["run"])
	created := got["created_at"].(string)
	_, err = time.Parse(time.RFC3339Nano, created)
	stateMust(t, err)
	if snap.InstanceID == "" || s.WorkspaceRoot == "" || head == "" {
		t.Fatal("missing dynamic facts")
	}
	want := rowMap(sample["expected"])
	wantRun := rowMap(want["run"])
	wantRun["created_at"], wantRun["instance_id"], wantRun["base_sha"] = created, snap.InstanceID, head
	wantRun["child_wt"] = strings.Replace(wantRun["child_wt"].(string), "$WORKSPACE", s.WorkspaceRoot, 1)
	item := rowMap(rowMap(wantRun["slices"])["first"])
	item["base_sha"], item["head_sha"] = head, head
	rowMap(item["spec"])["instance_id"] = snap.InstanceID
	item["wt_real"] = strings.Replace(item["wt_real"].(string), "$WORKSPACE", s.WorkspaceRoot, 1)
	if !reflect.DeepEqual(receipt, want) {
		t.Fatalf("receipt %#v want %#v", receipt, want)
	}
	opts.Goal = "different"
	_, err = e.BatchInit(repo, opts)
	stateRequireCode(t, err, "RUN_MANIFEST_CONFLICT")
	opts.RunID = nil
	another, err := e.BatchInit(repo, opts)
	stateMust(t, err)
	if len(another["run_id"].(string)) != 32 {
		t.Fatal(another["run_id"])
	}
}

func TestOCCBatchInitFailures(t *testing.T) {
	e, repo := engineRepo(t)
	opts, _ := batchExample(t)
	if _, err := e.BatchInit(filepath.Join(repo, "missing"), opts); err == nil {
		t.Fatal("missing repo")
	}
	invalid := ".."
	if _, err := e.BatchInit(repo, worktree.BatchInitOptions{RunID: &invalid}); err == nil {
		t.Fatal("bad run id")
	}
	_, err := e.BatchInit(repo, worktree.BatchInitOptions{Branch: "main"})
	stateRequireCode(t, err, "MAIN_BRANCH_DENY")
	_, err = e.BatchInit(repo, worktree.BatchInitOptions{Branch: "task"})
	stateRequireCode(t, err, "INVALID_SLICES")
	failure := errors.New("fence denied")
	e.Fence = func(path string) error {
		if filepath.Base(path) != ".git" {
			t.Fatal(path)
		}
		return failure
	}
	if _, err = e.BatchInit(repo, opts); !errors.Is(err, failure) {
		t.Fatal(err)
	}
	opts.Branch = "feat/task--dep-x"
	if _, err = e.BatchInit(repo, opts); err == nil {
		t.Fatal("orphan delegated run")
	}
	_, s, err := e.repository(repo)
	stateMust(t, err)
	_, err = savedBatchReceipt(s, "missing")
	stateRequireCode(t, err, "RUN_NOT_FOUND")
	if _, err = batchReceipt(s, map[string]any{"branch_contract": map[string]any{"bad": true}}); err == nil {
		t.Fatal("broken manifest")
	}
	dir, err := s.Subdir(vocab.RunLocksSubdir, true)
	stateMust(t, err)
	stateMust(t, os.WriteFile(filepath.Join(dir, "batch1.json"), []byte("bad"), 0600))
	opts.Branch = "task"
	_, err = e.BatchInit(repo, opts)
	stateRequireCode(t, err, "BAD_STATE_RECORD")
	blocked, other := engineRepo(t)
	_, otherState, err := blocked.repository(other)
	stateMust(t, err)
	stateMust(t, os.MkdirAll(filepath.Join(otherState.Root, vocab.LocksSubdir), 0700))
	stateMust(t, os.WriteFile(filepath.Join(otherState.Root, vocab.LocksSubdir, vocab.RunLocksSubdir), nil, 0600))
	_, err = blocked.BatchInit(other, opts)
	stateRequireCode(t, err, "BAD_STATE_PATH")
}

func TestOCCRunInitialization(t *testing.T) {
	e, repo := engineRepo(t)
	s := NewState(t.TempDir(), t.TempDir())
	_, err := e.initRun(filepath.Join(repo, "missing"), s, "x", "refs/heads/feat/a", "", SliceManifest{}, false)
	if err == nil {
		t.Fatal("missing checkout")
	}
	stateMust(t, s.SaveRun(runData("x", 1)))
	_, err = e.initRun(repo, s, "X", "refs/heads/feat/a", "", SliceManifest{}, false)
	stateRequireCode(t, err, "RUN_ID_CASE_CONFLICT")
	b := snapshot.NewBranchInstanceSnapshot("refs/heads/feat/task", "inst")
	b.Contract.Goal = "goal"
	b.Reviews = []worktree.BranchReviewRecord{{ContractVersion: b.ContractVersion, Verdict: "ISSUES_FOUND", OutPath: "archive"}}
	manifest := SliceManifest{Order: []string{"s"}, Specs: map[string]any{"s": map[string]any{"scope": map[string]any{"allowed": []any{"src/**"}, "protected": []any{}}, "edits": []any{}}}}
	run, err := startBranchRun(s, "y", "requested", "child", "base", b, manifest, false)
	stateMust(t, err)
	if run["goal"] != "goal" || run["prior_review"] != "archive" || rowMap(rowMap(run["slices"])["s"])["inline_edits"] != true {
		t.Fatal(run)
	}
	if got, err := s.Run("y", false); err != nil || got != nil {
		t.Fatal("prematurely published")
	}
	delete(rowMap(manifest.Specs["s"]), "scope")
	_, err = startBranchRun(s, "y", "", "", "", b, manifest, false)
	stateRequireCode(t, err, "BAD_SLICE_SPEC")
	nan := math.NaN()
	b.Contract.DeadlineTS = &nan
	if _, err = startBranchRun(s, "y", "", "", "", b, manifest, false); err == nil {
		t.Fatal("NaN accepted")
	}
	oid := vocab.CommitOID("sealed")
	b.MergedVerifiedSHA = &oid
	_, err = startBranchRun(s, "y", "", "", "", b, manifest, false)
	stateRequireCode(t, err, "BRANCH_INSTANCE_SEALED")
	b.MergedVerifiedSHA = nil
	b.Contract.DeadlineTS = nil
	broken := NewState(t.TempDir(), "ws")
	stateMust(t, os.WriteFile(broken.Root, nil, 0600))
	_, err = e.initRun(repo, broken, "x", "refs/heads/feat/a", "", SliceManifest{}, false)
	stateRequireCode(t, err, "BAD_STATE_PATH")
	_, err = startBranchRun(broken, "x", "", "", "", b, SliceManifest{}, true)
	stateRequireCode(t, err, "BAD_STATE_PATH")
}

func TestOCCDelegatedRun(t *testing.T) {
	f := recordExample(t)
	b := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(f.target), f.instance["instance_id"].(string))
	for pattern, code := range map[string]string{"src/main.go": "", "docs/**": "OUTSIDE_DELEGATION_SCOPE", "../bad": "INVALID_SCOPE"} {
		manifest := SliceManifest{Order: []string{"s"}, Specs: map[string]any{"s": map[string]any{"scope": map[string]any{"allowed": []any{pattern}, "protected": []any{}}}}}
		got, err := startBranchRun(f.state, "y", "", "", "", b, manifest, false)
		if code != "" {
			stateRequireCode(t, err, code)
		} else if err != nil || got["delegation_generation"] != 1 {
			t.Fatal(got, err)
		}
	}
	stateMust(t, os.Remove(f.record))
	_, err := startBranchRun(f.state, "y", "", "", "", b, SliceManifest{}, false)
	stateRequireCode(t, err, "DELEGATION_NOT_FOUND")
}

func TestOCCReplayIdentity(t *testing.T) {
	s := NewState(t.TempDir(), "ws")
	manifest := SliceManifest{Order: []string{"s"}, Specs: map[string]any{"s": map[string]any{}}}
	run := map[string]any{"run_id": "r", "target_ref": "refs/heads/feat/task", "manifest": manifest.Specs, "goal": "g", "planned_slices": manifest.Order, "instance_id": "missing"}
	check := func() error { return checkReplay(s, run, "refs/heads/feat/task", "g", manifest) }
	stateRequireCode(t, check(), "BRANCH_INSTANCE_MISMATCH")
	run["landed"] = true
	stateMust(t, check())
	delete(run, "landed")
	stateMust(t, os.WriteFile(s.Root, nil, 0600))
	stateRequireCode(t, check(), "BAD_STATE_PATH")
	rowMap(manifest.Specs["s"])["edits"] = false
	stateRequireCode(t, check(), "BAD_STATE_RECORD")
	run["request"] = map[string]any{}
	stateRequireCode(t, check(), "LEASE_REQUIRED")
}
