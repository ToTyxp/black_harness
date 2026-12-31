package system_test

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

// Frozen Python baseline 34b70c13aa33e8052f001f2d97695b91aea87f88.
// tests/assembly/_assembly_test_base.py PASS and test_assembly_branch_review.py
// test_standalone_submit_review_export_and_invalid_review_receipt.
const reviewPass = `{"verdict":"PASS","intent_aligned":true,"problem_summary":"Verified pinned checkout","issues":[],"assumptions":[],"open_items":[]}`

func reviewRuntime(t *testing.T) *workflow {
	t.Helper()
	p := buildPool(t)
	cli, base, env := poolCLI(t, p)
	runtime := filepath.Join(p.root, "runtime")
	bin, hooks := filepath.Join(runtime, "bin"), filepath.Join(runtime, "hooks")
	workflowOK(t, os.MkdirAll(bin, 0700))
	workflowOK(t, os.Mkdir(hooks, 0700))
	workflowOK(t, os.Link(cli, filepath.Join(bin, "bbx")))
	workflowOK(t, os.Link(p.daemon, filepath.Join(bin, "bbx-pool-daemon")))
	compileBBX(t, filepath.Join(bin, "bbx-git-hook"), "./assembly/cmd/bbx-git-hook")
	for _, name := range []string{"pre-commit", "commit-msg"} {
		workflowOK(t, os.Link(filepath.Join(bin, "bbx-git-hook"), filepath.Join(hooks, name)))
	}
	workflowOK(t, os.CopyFS(filepath.Join(p.root, "bbx-conductor", "prompts"), os.DirFS("../../boxes/conductor/prompts")))
	workflowOK(t, os.Symlink("/bin/sh", filepath.Join(p.root, "sh")))
	env = append(env, "XDG_CACHE_HOME="+filepath.Join(p.root, "cache"))
	p.setPeerReplies(t,
		peerReply{Mode: "completed", Text: `{"intent_aligned":true}`, Require: "trunk_final"},
		peerReply{Mode: "completed", Text: reviewPass, Require: "trunk_final"},
	)
	t.Cleanup(func() {
		if t.Failed() {
			return
		} // The shared peer cleanup handles failed scenarios.
		if p.loadState() {
			p.drainClient(t)
		} else {
			p.checkCleanup(t)
		}
	})
	return &workflow{t: t, root: p.root, repo: filepath.Join(p.root, "repo"), bin: filepath.Join(bin, "bbx"), base: base, env: env}
}

func reviewBranchState(w *workflow, branch, state string) object {
	w.t.Helper()
	rows := w.cli(0, "status", "--branch", branch)["branches"].([]any)
	if len(rows) != 1 {
		w.t.Fatalf("branch %s missing from status: %v", branch, rows)
	}
	row := rows[0].(object)
	if row["branch"] != branch || row["review_status"] != state {
		w.t.Fatalf("expected %s for %s, got %+v", state, branch, row)
	}
	return row
}

// Model execution and report validation are independent. Even a rejected
// report must retain the one successful transport event for its fixed turn.
func reviewTurnEvent(w *workflow, prior map[string]object) string {
	w.t.Helper()
	var id string
	for key, row := range reviewGateEvents(w.t, w.root) {
		if prior[key] != nil || row["component"] != "codex_runner" {
			continue
		}
		if row["action"] != "turn_complete" || row["exit_code"] != float64(0) || id != "" {
			w.t.Fatalf("unexpected turn event %+v", row)
		}
		id = key
	}
	if id == "" {
		w.t.Fatal("missing turn event")
	}
	return id
}

// Exercise the public CLI with a runtime that has no confirmation provider.
// This host has no scripted answer and performs no protocol translation.
const reviewHostSource = `package main

import (
 "context"
 "os"

 "bbx-go/assembly/cli"
 "bbx-go/assembly/container"
 "bbx-go/contracts/cli/grammar"
)

func build(ctx context.Context, _ grammar.Namespace) (*container.RuntimeContainer, error) {
 return container.BuildRuntime(container.RuntimeOptions{Done: ctx.Done()})
}

func main() {
 os.Exit(cli.Run(context.Background(), os.Args, os.Stdin, os.Stdout, build, cli.Dispatch))
}
`

func reviewWithoutDialog(w *workflow) *workflow {
	w.t.Helper()
	host := *w
	source := filepath.Join(w.root, "review-host.go")
	workflowOK(w.t, os.WriteFile(source, []byte(reviewHostSource), 0600))
	host.bin = filepath.Join(filepath.Dir(w.bin), "bbx-no-dialog")
	compileBBX(w.t, host.bin, source)
	return &host
}

func TestBBXReviewRuntime(t *testing.T) {
	w := reviewRuntime(t)
	const branch = "feat/review"
	const gate = "test -s result"
	row := w.cli(0, "branch", "--branch", branch, "--goal", "Deliver result", "--gate", gate, "--coordinator", "codex")
	instance, ok := row["instance_id"].(string)
	if row["coordinator"] != "codex" || !ok || instance == "" || filepath.Base(instance) != instance || !filepath.IsLocal(instance) {
		t.Fatal(row)
	}
	child, err := filepath.EvalSymlinks(row["child_wt"].(string))
	workflowOK(t, err)
	rel, err := filepath.Rel(w.root, child)
	if err != nil || !filepath.IsLocal(rel) || child == w.repo {
		t.Fatalf("invalid branch checkout %s", child)
	}
	commit := func(text string) string {
		t.Helper()
		workflowOK(t, os.WriteFile(filepath.Join(child, "result"), []byte(text), 0644))
		w.git(child, "add", "result")
		w.git(child, "commit", "-qm", "test(review):更新验收文件")
		return w.git(child, "rev-parse", "HEAD")
	}
	head := commit("initial\n")
	if head == w.base {
		t.Fatal("branch lacks a real change")
	}
	export := filepath.Join(w.root, "report.json")
	args := []string{"--branch", branch, "--out", export}
	before := reviewGateEvents(t, w.root)
	denied := w.cli(1, "review", args...)
	if denied["code"] != "INVALID_REVIEW_REPORT" {
		t.Fatalf("unexpected invalid report response %+v", denied)
	}
	rejectedTurn := reviewTurnEvent(w, before)
	state := reviewBranchState(w, branch, "UNREVIEWED")
	if latest, ok := state["latest_review"]; !ok || latest != nil {
		t.Fatalf("invalid report consumed a round: %+v", state)
	}
	for _, name := range []string{export, filepath.Join(w.root, "cache", "bbx-reviews")} {
		if _, err := os.Lstat(name); !os.IsNotExist(err) {
			t.Fatalf("invalid report persisted: %s (%v)", name, err)
		}
	}
	t.Logf("invalid report rejected without archive or round, event=%s", rejectedTurn)

	before = reviewGateEvents(t, w.root)
	accepted := w.cli(0, "review", args...)
	id := reviewTurnEvent(w, before)
	if id == rejectedTurn || accepted["preflight_event_id"] != id || accepted["instance_id"] != instance || accepted["reviewed_sha"] != head || accepted["repo_head_sha"] != head || accepted["main_base_sha"] != w.base {
		t.Fatalf("unbound review %+v", accepted)
	}
	if accepted["review_mode"] != "trunk_final" || accepted["round"] != float64(1) || accepted["verdict"] != "PASS" || accepted["intent_aligned"] != true || accepted["summary"] != "Verified pinned checkout" || accepted["out"] != export {
		t.Fatalf("unexpected accepted report %+v", accepted)
	}
	checks := accepted["preflight_checks"].(object)
	verified := checks["gate_verified"].(object)
	gateMS, modelMS := accepted["preflight_gate_ms"].(float64), accepted["review_llm_ms"].(float64)
	if verified["ok"] != true || verified["command"] != gate || verified["duration_ms"] != gateMS || gateMS < 0 || modelMS < 0 {
		t.Fatalf("missing gate or timing evidence %+v", accepted)
	}
	archive := accepted["out_path"].(string)
	if archive != filepath.Join(w.root, "cache", "bbx-reviews", instance, "r1.json") {
		t.Fatalf("wrong archive %s", archive)
	}
	info, err := os.Lstat(archive)
	workflowOK(t, err)
	if !info.Mode().IsRegular() || info.Mode().Perm() != 0400 {
		t.Fatalf("archive mode %v", info.Mode())
	}
	data, err := os.ReadFile(archive)
	workflowOK(t, err)
	exported, err := os.ReadFile(export)
	workflowOK(t, err)
	var got, want object
	workflowOK(t, json.Unmarshal(data, &got))
	workflowOK(t, json.Unmarshal([]byte(reviewPass), &want))
	if !bytes.Equal(data, exported) || !reflect.DeepEqual(got, want) {
		t.Fatalf("report differs from fixed response: %s", data)
	}
	fresh := reviewBranchState(w, branch, "FRESH")
	if fresh["head_sha"] != head || fresh["latest_review"].(object)["reviewed_sha"] != head {
		t.Fatal("review not tied to branch HEAD", fresh)
	}
	t.Logf("accepted round 1 on %s, event=%s gate_ms=%v fixed_response_ms=%v", head, id, gateMS, modelMS)

	// test_codex_confirmation.py requires positive confirmation. This isolated
	// CLI has no dialog provider and receives no affirmative input.
	refused := reviewWithoutDialog(w).cli(1, "merge-main", branch, head)
	if refused["code"] != "MERGE_CONFIRMATION_REQUIRED" || refused["reason"] != "unavailable" {
		t.Fatalf("missing confirmation did not reject merge: %+v", refused)
	}
	if w.git(w.repo, "rev-parse", "refs/heads/main") != w.base || w.git(w.repo, "status", "--porcelain") != "" || w.git(child, "rev-parse", "HEAD") != head {
		t.Fatal("rejected merge mutated Git")
	}
	if !reflect.DeepEqual(fresh, reviewBranchState(w, branch, "FRESH")) {
		t.Fatal("rejected merge changed review state")
	}

	// test_wave_a_plan_tree_review2.py distinguishes a new tip from its review.
	next := commit("new tip\n")
	stale := reviewBranchState(w, branch, "HEAD_ADVANCED")
	if next == head || stale["head_sha"] != next || stale["latest_review"].(object)["reviewed_sha"] != head {
		t.Fatal("stale history lost", stale)
	}
	// Only the stale ID goes to the real entry point. A changed tip must be
	// rejected before any request for confirmation.
	mismatch := w.cli(1, "merge-main", branch, head)
	if mismatch["code"] != "CHILD_SHA_MISMATCH" {
		t.Fatalf("stale reviewed SHA was not rejected: %+v", mismatch)
	}
	if w.git(w.repo, "rev-parse", "refs/heads/main") != w.base || w.git(w.repo, "status", "--porcelain") != "" || w.git(child, "rev-parse", "HEAD") != next || w.git(child, "status", "--porcelain") != "" {
		t.Fatal("stale merge request changed Git")
	}
	if !reflect.DeepEqual(stale, reviewBranchState(w, branch, "HEAD_ADVANCED")) {
		t.Fatal("stale merge request changed review state")
	}
	t.Logf("production CLI rejected old review %s at tip %s: %s", head, next, mismatch["code"])
	preserved, err := os.ReadFile(archive)
	workflowOK(t, err)
	if !bytes.Equal(preserved, data) {
		t.Fatal("prior report changed")
	}
	events := reviewGateEvents(t, w.root)
	if events[id] == nil || events[rejectedTurn] == nil {
		t.Fatal("lost a completed turn event")
	}
	for key, event := range events {
		if event["component"] == "codex_runner" && key != id && key != rejectedTurn {
			t.Fatalf("unexpected additional turn %s", key)
		}
		if event["action"] == "merge_main" && event["exit_code"] == float64(0) {
			t.Fatal("merge recorded without confirmation")
		}
	}
	t.Logf("merge denied %s/%s, main remains %s, branch %s is HEAD_ADVANCED", refused["code"], refused["reason"], w.base, next)
}
