package worktree_occ

import (
	"errors"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/vocab"
)

func rebaseGit(t *testing.T, repo string, args ...string) string {
	t.Helper()
	cmd := exec.Command("git", args...)
	cmd.Dir = repo
	cmd.Env = []string{"HOME=" + repo, "PATH=" + os.Getenv("PATH"), "TMPDIR=" + repo}
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("git %v: %s %v", args, out, err)
	}
	return strings.TrimSpace(string(out))
}

func replayTestRepo(t *testing.T, path, baseText, targetPath, targetText string) (string, string, string) {
	t.Helper()
	repo := t.TempDir()
	rebaseGit(t, repo, "init", "-qb", "main")
	write := func(file, text string) string {
		filename := filepath.Join(repo, file)
		if err := os.MkdirAll(filepath.Dir(filename), 0755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filename, []byte(text), 0644); err != nil {
			t.Fatal(err)
		}
		rebaseGit(t, repo, "add", file)
		rebaseGit(t, repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org", "commit", "-qm", "fixture")
		return rebaseGit(t, repo, "rev-parse", "HEAD")
	}
	base := write(path, baseText)
	target := write(targetPath, targetText)
	return repo, base, target
}

func replayInput(base string) (map[string]any, map[string]any) {
	item := map[string]any{"slice_id": "S", "base_sha": base, "head_sha": base, "generation": 1, "spec_version": 1, "spec": map[string]any{}, "rounds": []any{}, "attempts_used": 0, "ready": true}
	run := map[string]any{"run_id": "R", "target_ref": vocab.MainRef, "base_sha": base, "instance_id": "I", "goal": "task", "branch_contract": map[string]any{"goal": "task"}, "slices": map[string]any{"S": item}}
	return run, item
}

func exportForRebase(t *testing.T, repo string, run, item map[string]any, field map[string]any, scope string) map[string]any {
	t.Helper()
	base := roundText(item["base_sha"])
	raw := []any{field}
	spec := map[string]any{"instance_id": "I", "scope": map[string]any{"allowed": []any{scope}, "protected": []any{}}, "intent": "task", "edits": raw}
	item["spec"] = spec
	edits, err := batchedits.ParseBatchEdits(raw, false)
	if err != nil {
		t.Fatal(err)
	}
	attempt := map[string]any{
		"round_id": "r1", "spec": spec, "spec_version": 1, "base_sha": base, "expected_head_sha": base,
		"generation": 1, "dispatch_kind": "worker", "state": "finished", "dynamic_read_pins": []any{},
		"turn": roundTurnData(runner.TurnResult{OK: true, WorkerState: workerString("completed"), Edits: edits}),
	}
	item["rounds"] = []any{attempt}
	oid, err := Export(repo, run, item, attempt, edits, "")
	if err != nil {
		t.Fatal(err)
	}
	attempt["candidate_round_id"], attempt["pinned_oid"] = "r1", oid
	evidence, err := ImportCandidate(repo, run, item, attempt)
	if err != nil {
		t.Fatal(err)
	}
	maps.Copy(attempt, evidence)
	item["head_sha"] = oid
	return attempt
}

func TestOCCRebaseContract(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occ_rebase.json")
	if err != nil {
		t.Fatal(err)
	}
	cases := roundList(fixture["cases"])
	if len(cases) != 1 || fixture["baseline"] != "34b70c13aa33e8052f001f2d97695b91aea87f88" {
		t.Fatal("missing rebase fixture")
	}
	for _, raw := range cases {
		tc := roundObject(raw)
		path := roundText(tc["file"])
		repo, base, target := replayTestRepo(t, path, roundText(tc["base"]), path, roundText(tc["target"]))
		run, item := replayInput(base)
		att := exportForRebase(t, repo, run, item, map[string]any{"op": "replace", "path": path, "new": tc["new"]}, roundText(tc["scope"]))
		original := item["head_sha"]
		attempt, err := RebasePrepare(repo, run, item, worktree.BranchInstanceSnapshot{})
		if err != nil || !reflect.DeepEqual(attempt["rebase_conflicts"], tc["conflicts"]) || attempt["conflict_tree"] == nil || item["head_sha"] != original {
			t.Fatalf("replay: %+v %v", attempt, err)
		}
		pending := roundObject(item["pending_f3_rebase"])
		if pending["target_tip"] != target || pending["generation"] != 2 || pending["old_head_sha"] != att["head_sha"] {
			t.Fatalf("journal: %+v", pending)
		}
	}
}

func requireRebaseError(t *testing.T, err error, code string) {
	t.Helper()
	var e *vocab.BbxError
	if !errors.As(err, &e) || e.Code != code {
		t.Fatalf("want %s, got %#v %v", code, e, err)
	}
}
func TestRebaseConflictRecords(t *testing.T) {
	for _, raw := range []string{"tree\x00", "tree\x00broken", "tree\x00100644 a 4\tsrc/f"} {
		_, err := mergeStages([]byte(raw), "source")
		requireRebaseError(t, err, "REBASE_NON_TEXT_CONFLICT")
	}
	repo, base, target := replayTestRepo(t, "src/f", "base\n", "src/f", "target\n")
	run, item := replayInput(base)
	attempt := exportForRebase(t, repo, run, item, map[string]any{"op": "replace", "path": "src/f", "new": "candidate\n"}, "src/**")
	source := roundText(attempt["pinned_oid"])
	manifest := []map[string]any{{"path": "src/f", "op": "modify"}}
	scope := roundObject(roundObject(item["spec"])["scope"])
	merged, err := MergeTree(repo, true, "-z", "--merge-base="+base, target, source)
	if err != nil || merged.ReturnCode != 1 {
		t.Fatalf("unexpected merge %v %v", merged, err)
	}
	_, _, err = checkedRebaseTree(repo, target, base, source, scope, nil, merged)
	requireRebaseError(t, err, "REBASE_NON_TEXT_CONFLICT")
	_, err = textConflicts(repo, merged.Stdout, target, base, source, manifest)
	requireRebaseError(t, err, "REBASE_NON_TEXT_CONFLICT")
	if _, err = textConflicts(repo, merged.Stdout, "missing", target, source, manifest); err == nil {
		t.Fatal("unknown parent")
	}
	if _, err = textConflicts(repo, nil, base, target, source, nil); err == nil {
		t.Fatal("no conflicts")
	}
	merged.Stdout = append([]byte("bad-tree"), merged.Stdout[40:]...)
	if _, _, err = checkedRebaseTree(repo, target, base, source, scope, manifest, merged); err == nil {
		t.Fatal("unreadable merged tree")
	}
	_, _, err = checkedRebaseTree(repo, target, base, source, scope, manifest, GitResult{ReturnCode: 23})
	requireRebaseError(t, err, "GIT_FAILED")
	t.Setenv("PATH", t.TempDir())
	if _, _, err = rebaseMerge(filepath.Join(repo, "missing"), target, base, source, nil, nil); err == nil {
		t.Fatal("vanished repo")
	}
	f := conflictFile{path: "p"}
	trees := [3]map[string]Entry{}
	for i := 1; i <= 2; i++ {
		f.stages[i] = conflictStage{"100644", "missing"}
		trees[i] = map[string]Entry{"p": {Mode: "100644", OID: "missing"}}
	}
	if _, err := conflictDocument(repo, f, trees); err == nil {
		t.Fatal("unreadable blob")
	}
	f.stages[1].mode = "120000"
	trees[1]["p"] = Entry{Mode: "120000", OID: "missing"}
	_, err = conflictDocument(repo, f, trees)
	requireRebaseError(t, err, "REBASE_NON_TEXT_CONFLICT")
}

func TestRebasePrepareAndFinish(t *testing.T) {
	repo, base, target := replayTestRepo(t, "src/f", "a\n", "src/g", "b\n")
	run, item := replayInput(base)
	snapshot := worktree.BranchInstanceSnapshot{}
	result, err := RebasePrepare(repo, run, item, snapshot)
	if err != nil || len(result) != 0 {
		t.Fatalf("base-only rebase %+v %v", result, err)
	}
	pending := roundObject(item["pending_f3_rebase"])
	if pending["generation"] != 2 || pending["old_staged_oid"] != nil || pending["spec_sha256"] != "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a" {
		t.Fatal(pending)
	}
	if err := SettleImport(repo, nil, run, item, nil); err != nil {
		t.Fatal(err)
	}
	if _, err := RebasePrepare(repo, run, item, snapshot); err != nil {
		t.Fatalf("resume clean: %v", err)
	}
	if err := RebaseFinish(repo, run, item, nil); err != nil || item["pending_f3_rebase"] == nil {
		t.Fatal("published without audit")
	}
	attempt := map[string]any{"fence_ok": true, "base_sha": base, "head_sha": "pinned", "pinned_oid": "pinned"}
	requireRebaseError(t, RebaseFinish(repo, run, item, attempt), "CANDIDATE_MISMATCH")
	attempt["base_sha"] = target
	pending["old_staged_oid"] = base
	if err := RebaseFinish(repo, run, item, attempt); err == nil {
		t.Fatal("unproven stage accepted")
	}
	pending["old_staged_oid"] = nil
	if err := RebaseFinish(repo, run, item, attempt); err != nil || item["pending_f3_rebase"] != nil || item["head_sha"] != "pinned" || item["base_sha"] != target || len(roundList(item["rebases"])) != 1 {
		t.Fatalf("finish %+v %v", item, err)
	}
	if roundOptionOrNil(target) == nil {
		t.Fatal("lost old ref")
	}
}

func TestRebasePrepareErrors(t *testing.T) {
	repo, base, target := replayTestRepo(t, "src/f", "a\n", "src/g", "b\n")
	run, item := replayInput(base)
	snapshot := worktree.BranchInstanceSnapshot{}
	reject := func(code string) {
		t.Helper()
		generation := item["generation"]
		_, err := RebasePrepare(repo, run, item, snapshot)
		if code != "" {
			requireRebaseError(t, err, code)
		} else if err == nil {
			t.Fatal("unexpected replay")
		}
		if item["generation"] != generation {
			t.Fatal("failed preflight advanced generation")
		}
	}
	if err := SettleImport(repo, nil, run, item, nil); err != nil {
		t.Fatal(err)
	}
	run["request"] = true
	run["contract_version"] = 1
	reject("BRANCH_CONTRACT_CHANGED")
	delete(run, "request")
	item["pending_f3_rebase"] = map[string]any{}
	reject("REBASE_INTERRUPTED")
	requireRebaseError(t, RebaseFinish(repo, run, item, nil), "REBASE_INTERRUPTED")
	item["pending_f3_rebase"] = map[string]any{"old_staged_oid": nil, "target_tip": base}
	reject("REBASE_INTERRUPTED")
	delete(item, "pending_f3_rebase")
	run["target_ref"] = "refs/heads/missing"
	reject("INVALID_REBASE_TARGET")
	run["target_ref"] = vocab.MainRef
	actual := repo
	repo = filepath.Join(repo, "missing")
	reject("")
	repo = actual
	item["base_sha"] = "missing"
	reject("")
	item["base_sha"] = target
	reject("REBASE_TARGET_UNCHANGED")
	rebaseGit(t, repo, "update-ref", "refs/heads/behind", base)
	run["target_ref"] = "refs/heads/behind"
	reject("INVALID_REBASE_TARGET")
	run["target_ref"] = vocab.MainRef
	item["base_sha"] = base
	item["head_sha"] = "foreign"
	reject("")
	item["head_sha"] = base
	item["spec"] = map[string]any{"bad": make(chan int)}
	reject("")
}

func TestRebaseReplayEvidence(t *testing.T) {
	repo, base, target := replayTestRepo(t, "src/f", "a\n", "src/g", "b\n")
	run, item := replayInput(base)
	att := exportForRebase(t, repo, run, item, map[string]any{"op": "replace", "path": "src/f", "new": "new\n"}, "src/**")
	source := roundText(item["head_sha"])
	snapshot := worktree.BranchInstanceSnapshot{}
	if err := auditDisplacedHead(repo, run, item); err != nil {
		t.Fatal(err)
	}
	snapshot.Contract.Protect = []string{"src/f"}
	_, err := RebasePrepare(repo, run, item, snapshot)
	requireRebaseError(t, err, "GIT_FENCE_DENY")
	snapshot.Contract.Protect = nil
	replay, err := RebasePrepare(repo, run, item, snapshot)
	if err != nil || len(roundList(replay["prior_deliverables"])) != 1 || roundText(replay["replay_tree"]) == "" {
		t.Fatalf("replay %+v %v", replay, err)
	}
	if _, err = replayRebase(repo, run, item, target, base, source, nil); err != nil {
		t.Fatal(err)
	}
	if _, err = replayHandoff(repo, target, "missing", nil, nil, item, att, nil); err == nil {
		t.Fatal("invalid replay tree")
	}
	_, err = replayHandoff(repo, target, roundText(replay["replay_tree"]), nil, nil, item, map[string]any{}, nil)
	requireRebaseError(t, err, "CANDIDATE_REBUILD_REQUIRED")
	att["dynamic_read_pins"] = []any{map[string]any{"path": "src/f", "blob_oid": "x"}}
	resumed, err := resumeRebaseTree(repo, target, item, att, nil)
	if err != nil {
		t.Fatal(err)
	}
	roundObject(roundList(resumed["prior_deliverables"])[0])["path"] = "mutated"
	roundObject(roundList(resumed["dynamic_read_pins"])[0])["blob_oid"] = "mutated"
	if roundObject(roundList(roundObject(att["turn"])["deliverables"])[0])["path"] != "src/f" || roundObject(roundList(att["dynamic_read_pins"])[0])["blob_oid"] != "x" {
		t.Fatal("resumed attempt mutated original evidence")
	}
	if _, err := resumeRebaseTree(repo, target, item, att, []string{"src/f"}); err == nil {
		t.Fatal("protected resume")
	}
	if _, err := resumeRebaseTree(repo, target, item, map[string]any{"pinned_oid": "missing"}, nil); err == nil {
		t.Fatal("invalid resumed tree")
	}
	reject := func(tip string) {
		t.Helper()
		if _, err := replayRebase(repo, run, item, tip, base, source, nil); err == nil {
			t.Fatal("unexpected replay")
		}
	}
	reject("missing")
	att["spec"].(map[string]any)["edits"].([]any)[0].(map[string]any)["new"] = "changed"
	reject(target)
	delete(att, "dynamic_read_pins")
	reject(target)
	att["state"] = "started"
	reject(target)
	att["candidate_round_id"] = "missing"
	reject(target)
	att["fence_ok"] = false
	reject(target)
	item["pending_rebase"] = map[string]any{}
	reject(target)
	if _, _, err := recastSource(repo, run, item, map[string]any{}); err == nil {
		t.Fatal("invalid retirement")
	}
}

func TestRebaseSettleDisplaced(t *testing.T) {
	repo, base, target := replayTestRepo(t, "src/f", "a\n", "src/g", "b\n")
	state := NewState(filepath.Join(repo, ".git"), t.TempDir())
	run, item := replayInput(base)
	run["bad"] = make(chan int)
	if err := restoreDisplaced(repo, state, run, item, target); err == nil {
		t.Fatal("invalid storage")
	}
	delete(run, "bad")
	item["head_sha"] = target
	if err := restoreDisplaced(repo, state, run, item, target); err == nil {
		t.Fatal("missing owner")
	}
	item["head_sha"] = base
	att := exportForRebase(t, repo, run, item, map[string]any{"op": "replace", "path": "src/f", "new": "new\n"}, "src/**")
	source := roundText(item["head_sha"])
	ref := ImportedRef("R", "S")
	rebaseGit(t, repo, "update-ref", ref, target, source)
	if err := restoreDisplaced(repo, state, run, item, target); err != nil {
		t.Fatal(err)
	}
	if oid, err := RefOID(repo, ref); err != nil || oid != source {
		t.Fatal("did not restore original ref")
	}
	item["head_sha"] = base
	att["state"] = "started"
	att["fence_ok"], att["ok"], att["staged"], att["head_sha"] = nil, false, false, base
	delete(att, "full_commits")
	item["retired_imports"] = []any{}
	if _, retired, err := recastSource(repo, run, item, nil); err != nil || retired != source {
		t.Fatalf("withdraw imported %s %v", retired, err)
	}
	if err := SettleImport(repo, state, run, item, nil); err != nil {
		t.Fatalf("settle interrupted: %#v", err)
	}
	if len(roundList(item["retired_imports"])) != 1 {
		t.Fatal("missing interrupted import evidence")
	}
}
func TestRebaseResumeInterrupted(t *testing.T) {
	repo, base, target := replayTestRepo(t, "src/f", "start", "src/g", "next")
	run, item := replayInput(target)
	att := exportForRebase(t, repo, run, item, map[string]any{"op": "replace", "path": "src/f", "new": "replacement"}, "src/**")
	digest, err := Digest(item["spec"])
	if err != nil {
		t.Fatal(err)
	}
	pending := map[string]any{"old_staged_oid": nil, "target_tip": target, "old_head_sha": base, "old_base_sha": base, "generation": 2, "spec_version": 1, "spec_sha256": digest}
	item["generation"], item["base_sha"], item["head_sha"], item["pending_f3_rebase"] = 2, base, base, pending
	att["generation"], att["fence_ok"], att["head_sha"], att["ok"], att["staged"] = 2, nil, target, false, false
	delete(att, "full_commits")
	replay, err := resumeRebase(repo, run, item, pending, nil)
	if err != nil || replay["replay_tree"] == nil {
		t.Fatalf("recovered %v %#v", replay, err)
	}
	att["candidate_round_id"] = "other"
	if _, err := resumeRebase(repo, run, item, pending, nil); err == nil {
		t.Fatal("unowned import resumed")
	}
}
