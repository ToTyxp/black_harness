package reviewengine

import (
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"bbx-go/contracts/policies/reviewpolicy"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/ports/review"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

const passing = `{"verdict":"PASS","intent_aligned":true,"problem_summary":"Gate passed.","issues":[],"assumptions":[],"open_items":[]}`

type fixedOCC struct {
	testGate
	pinned                                        worktree.BranchReviewSnapshot
	opens, closes, cows, releases, stops, commits int
	openErr, cowErr, closeErr, commitErr          error
	beforeCommit                                  func(worktree.CommitBranchReviewOptions) error
	report                                        map[string]any
	options                                       worktree.CommitBranchReviewOptions
}

func (f *fixedOCC) OpenBranchReview(repo, branch string) (worktree.BranchReviewSnapshot, func() error, error) {
	f.opens++
	return f.pinned.Frozen(), func() error { f.closes++; return f.closeErr }, f.openErr
}

func (f *fixedOCC) CreateCowSandbox(path string) (worktree.CowHandle, func() error, error) {
	f.cows++
	handle := worktree.CowHandle{Checkout: filepath.Join(filepath.Dir(path), "runner"), MarkStopped: func() error { f.stops++; return nil }}
	return handle, func() error { f.releases++; return nil }, f.cowErr
}

func (f *fixedOCC) CommitBranchReview(repo string, r worktree.BranchReviewSnapshot, report map[string]any, o worktree.CommitBranchReviewOptions) (worktree.BranchReviewRecord, error) {
	f.commits++
	f.report, f.options = report, o
	if f.commitErr != nil {
		return worktree.BranchReviewRecord{}, f.commitErr
	}
	if f.beforeCommit != nil {
		if err := f.beforeCommit(o); err != nil {
			return worktree.BranchReviewRecord{}, err
		}
	}
	path := filepath.Join(repo, "archive.json")
	if err := o.ValidateOutput(path, true); err != nil {
		return worktree.BranchReviewRecord{}, err
	}
	if o.Out != nil {
		if err := o.ValidateOutput(*o.Out, false); err != nil {
			return worktree.BranchReviewRecord{}, err
		}
	}
	return worktree.BranchReviewRecord{
		Round: len(r.Reviews) + 1, ContractVersion: r.ContractVersion, ReviewedSHA: r.HeadSHA, MainBaseSHA: r.MainBaseSHA,
		DiffStat: r.DiffStat, OutPath: path, Verdict: report["verdict"].(string), IntentAligned: report["intent_aligned"].(bool),
		GateOnlyRefresh: o.GateOnlyRefresh, FrozenObjectiveReviewed: o.FrozenObjectiveReviewed, PlanSHA256: o.PlanSHA256,
		BaseRef: r.BaseRef, PriorReviewedSHA: o.PriorReviewedSHA, ReviewMode: o.ReviewMode,
	}, nil
}

type fixedRunner struct {
	runner.CodexRunnerPort
	request runner.TurnRequest
	result  runner.TurnResult
	action  func()
	calls   int
	err     error
}

func (f *fixedRunner) RunTurn(req runner.TurnRequest, _ *string) (runner.TurnResult, error) {
	f.request = req
	f.calls++
	if f.action != nil {
		f.action()
	}
	return f.result, f.err
}

type fixedGuard struct {
	guard.SecurityGuardPort
	pathChecks, gateChecks int
	rejectPath, rejectGate int
	paths                  map[string]any
	cwd                    string
	archive                bool
}

func (f *fixedGuard) ValidateBBXPaths(command string, args map[string]any, cwd string, child *string, archive bool) (*string, error) {
	f.paths, f.archive = args, archive
	f.cwd = cwd
	f.pathChecks++
	if f.rejectPath == f.pathChecks {
		return ptr("blocked"), nil
	}
	return nil, nil
}

func (f *fixedGuard) ValidateVerifyCommand(command, cwd string) (*string, error) {
	f.gateChecks++
	if f.gateChecks == f.rejectGate {
		return ptr("not allowed"), nil
	}
	return nil, nil
}

type reviewHarness struct {
	engine   ReviewEngine
	req      review.ReviewRequest
	occ      *fixedOCC
	runner   *fixedRunner
	guard    *fixedGuard
	events   int
	event    string
	eventErr error
}

func writeTestFile(t *testing.T, path, body string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(body), 0600); err != nil {
		t.Fatal(err)
	}
}

func harness(t *testing.T) *reviewHarness {
	t.Helper()
	root := t.TempDir()
	h := &reviewHarness{req: review.NewReviewRequest(root, "feat/tree"), event: "event"}
	h.occ = &fixedOCC{pinned: reviewSnapshot(root)}
	h.occ.result = worktree.VerifyResult{OK: true, Command: "make check"}
	h.runner = &fixedRunner{result: runner.TurnResult{OK: true, RawText: passing}}
	h.guard = &fixedGuard{}
	writeTestFile(t, filepath.Join(root, promptAsset), "Review\r\n")
	writeTestFile(t, filepath.Join(root, schemaAsset), `{"type":"object"}`)
	h.engine = ReviewEngine{OCC: h.occ, Runner: h.runner, Guard: h.guard, PromptsDir: root, RecordTurnEvent: func(_ ledger.FactLedgerPort, path string, turn runner.TurnResult, start time.Time) (string, error) {
		h.events++
		if path != root || start.IsZero() || !turn.OK && turn.ExitCode == 0 || h.occ.stops != 0 {
			t.Fatal("event recorded with stale context or after checkout release")
		}
		return h.event, h.eventErr
	}}
	return h
}

func (h *reviewHarness) history(t *testing.T, sync bool) {
	t.Helper()
	r := pinnedHistory(h.occ.pinned)
	prior := filepath.Join(h.req.Repo, "prior.json")
	writeTestFile(t, prior, passing)
	r.Reviews[0].OutPath = prior
	r.PriorReview = &prior
	if sync {
		r = synchronized(r)
	}
	h.occ.pinned = r
}

func TestReviewEngine(t *testing.T) {
	type sample struct {
		Name                                        string
		Verify, Turn, Archive, Event, Stopped, Exit int
		Result                                      map[string]any
	}
	for _, tc := range samples[sample](t, "review_engine") {
		t.Run(tc.Name, func(t *testing.T) {
			h := harness(t)
			switch tc.Name {
			case "fresh":
			case "delta":
				h.history(t, false)
				writeTestFile(t, *h.occ.pinned.PriorReview, `{"verdict":"ISSUES_FOUND","intent_aligned":true,"problem_summary":"Gate passed.","issues":[{"severity":"P1","title":"Wrong result","location":"a.py:3","fix":"Return the value."}],"assumptions":[],"open_items":[]}`)
				h.occ.pinned.Reviews[0].Verdict = "ISSUES_FOUND"
			case "sync":
				h.history(t, true)
			case "failed":
				h.runner.result = runner.TurnResult{Reason: "timeout", PreflightEventID: ptr("runner")}
			case "stopped_unknown":
				h.runner.result = runner.TurnResult{ExitCode: 75, StopUnconfirmed: true}
			case "blocked":
				h.occ.pinned.ChangedFiles = []string{"locked/a"}
			default:
				t.Fatal(tc.Name)
			}
			var port review.ReviewPort = h.engine
			out, err := port.RunReview(h.req)
			if err != nil || out.ExitCode != tc.Exit {
				t.Fatalf("got %d %v, want %d", out.ExitCode, err, tc.Exit)
			}
			if h.occ.calls != tc.Verify || h.runner.calls != tc.Turn || h.occ.commits != tc.Archive || h.occ.stops != tc.Stopped || h.events != tc.Event || h.occ.closes != 1 || h.occ.releases != tc.Turn {
				t.Fatalf("gate/turn/archive/stop/event/close/release: %d/%d/%d/%d/%d/%d/%d", h.occ.calls, h.runner.calls, h.occ.commits, h.occ.stops, h.events, h.occ.closes, h.occ.releases)
			}
			got := out.ToDict()
			if checks, ok := got["preflight_checks"].(map[string]any); ok {
				if got["preflight_gate_ms"] != checks["preflight_gate_ms"] {
					t.Fatal("inconsistent gate evidence")
				}
				if tc.Archive != 0 && (got["preflight_gate_ms"] != *h.occ.options.PreflightGateMS || got["review_llm_ms"] != *h.occ.options.ReviewLLMMS) {
					t.Fatal("wrong archived timing")
				}
				normalizeGateTime(t, checks)
				got["preflight_gate_ms"] = 0
				elapsed := got["review_llm_ms"].(int)
				if elapsed < 0 || tc.Turn == 0 && elapsed != 0 {
					t.Fatalf("invalid runner duration %d", elapsed)
				}
				got["review_llm_ms"] = 0
			}
			for _, key := range []string{"out", "out_path"} {
				if actual, ok := got[key].(string); ok {
					got[key] = strings.ReplaceAll(actual, h.req.Repo, "$ROOT")
				}
			}
			equalWire(t, got, tc.Result)
		})
	}
}

func TestReviewGuardAndInputs(t *testing.T) {
	for _, tc := range []struct {
		name, code string
		change     func(*reviewHarness)
	}{
		{"model", "INVALID_ARGUMENTS", func(h *reviewHarness) { h.req.Model = ptr(" ") }},
		{"path", "HOST_PATH_DISALLOWED", func(h *reviewHarness) { h.guard.rejectPath = 1 }},
		{"child_path", "HOST_PATH_DISALLOWED", func(h *reviewHarness) { h.guard.rejectPath = 2 }},
		{"gate", "VERIFY_CMD_DISALLOWED", func(h *reviewHarness) { h.req.Gate = ptr("gate"); h.guard.rejectGate = 1 }},
		{"frozen_gate", "VERIFY_CMD_DISALLOWED", func(h *reviewHarness) { h.guard.rejectGate = 1 }},
		{"subbranch", "SUBBRANCH_REVIEW_DISALLOWED", func(h *reviewHarness) { h.occ.pinned.BaseRef = "refs/heads/sub" }},
		{"missing_plan", "SOURCE_FILE_NOT_FOUND", func(h *reviewHarness) { h.req.Plan = ptr(filepath.Join(h.req.Repo, "absent")) }},
		{"missing_goal", "REVIEW_OBJECTIVE_REQUIRED", func(h *reviewHarness) { h.occ.pinned.Contract.Goal = " " }},
		{"no_gate", "REVIEW_GATE_REQUIRED", func(h *reviewHarness) { h.occ.pinned.Contract.Gate = "" }},
		{"session", "AGY_SESSION_NOT_FOUND", func(h *reviewHarness) { h.req.AgySession = ptr("bad/session") }},
		{"empty_plan", "REVIEW_OBJECTIVE_REQUIRED", func(h *reviewHarness) {
			h.occ.pinned.Contract.Goal = ""
			h.req.Plan = ptr(filepath.Join(h.req.Repo, "plan"))
			writeTestFile(t, *h.req.Plan, " \t\r\n")
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h := harness(t)
			tc.change(h)
			_, err := h.engine.RunReview(h.req)
			requireDomain(t, err, tc.code, 2)
			if h.occ.calls != 0 || h.occ.opens != h.occ.closes || h.runner.calls != 0 {
				t.Fatal("invalid request reached a gate or leaked a pin")
			}
		})
	}
}

func TestReviewPrimarySession(t *testing.T) {
	h := harness(t)
	root := h.req.Repo
	alias := filepath.Join(root, "alias")
	if err := os.Symlink(root, alias); err != nil {
		t.Fatal(err)
	}
	t.Setenv("HOME", alias)
	t.Chdir(root)
	brain := filepath.Join(root, ".gemini/antigravity/brain")
	session := filepath.Join(brain, "example")
	plan := filepath.Join(session, "plan.md")
	writeTestFile(t, plan, "Delivery plan")
	h.occ.pinned.Contract.Plan = &plan
	h.req.Focus = ptr(" Watch wiring ")
	h.req.Model = ptr("custom")
	h.req.Effort = ptr("max")
	h.req.Out = ptr("export.json")
	h.req.Gate = ptr("ignored")
	h.req.PriorReview = ptr(filepath.Join(root, "manual.json"))
	writeTestFile(t, *h.req.PriorReview, "{}")
	result, err := h.engine.RunReview(h.req)
	if err != nil {
		t.Fatal(err)
	}
	turn := h.runner.request
	if turn.Role != "review" || turn.Sandbox != "cow" || text(turn.Model) != "custom" || text(turn.Effort) != "max" || turn.Repo != h.occ.pinned.ChildWT || turn.CWD != filepath.Join(root, "runner") {
		t.Fatalf("wrong turn %+v", turn)
	}
	if !strings.Contains(text(turn.Instructions), "Under AGY session "+session) || !strings.Contains(text(turn.Instructions), "strictly read-only") || strings.Contains(turn.Prompt, "Delivery plan") || turn.OutputSchema["type"] != "object" {
		t.Fatalf("lost instructions: %q", text(turn.Instructions))
	}
	var envelope map[string]any
	if err := json.Unmarshal([]byte(turn.Prompt), &envelope); err != nil {
		t.Fatal(err)
	}
	objective := envelope["objective"].(map[string]any)
	if objective["plan"] != plan || objective["focus"] != "Watch wiring" || envelope["scope"].(map[string]any)["prior_review"] != *h.req.PriorReview {
		t.Fatalf("wrong objective: %v", envelope)
	}
	if result.ToDict()["out"] != filepath.Join(root, "export.json") || h.guard.archive || h.guard.paths["out"] != result.ToDict()["out"] || result.ToDict()["plan_sha256"] != fmt.Sprintf("%x", sha256.Sum256([]byte("Delivery plan"))) {
		t.Fatal("wrong output binding")
	}
	for _, raw := range []string{"example", session, filepath.Join(alias, ".gemini/antigravity/brain/example")} {
		got, err := sessionDir(plan, &raw)
		if err != nil || text(got) != session {
			t.Fatalf("session %q: %v %v", raw, text(got), err)
		}
	}
	if err := os.Symlink(session, filepath.Join(brain, "link")); err != nil {
		t.Fatal(err)
	}
	for _, raw := range []string{"link", session + "/../example", "bad'name"} {
		_, err := sessionDir(plan, &raw)
		requireDomain(t, err, "AGY_SESSION_NOT_FOUND", 2)
	}
	if err := os.Mkdir(filepath.Join(brain, "another"), 0700); err != nil {
		t.Fatal(err)
	}
	_, err = sessionDir(plan, ptr("another"))
	requireDomain(t, err, "AGY_SESSION_MISMATCH", 2)
	_, err = sessionDir(filepath.Join(brain, "missing", "plan"), nil)
	requireDomain(t, err, "AGY_SESSION_NOT_FOUND", 2)
}

func TestReviewPlanRace(t *testing.T) {
	for _, remove := range []bool{false, true} {
		h := harness(t)
		h.history(t, true)
		plan := filepath.Join(h.req.Repo, "plan")
		writeTestFile(t, plan, "v1")
		h.occ.pinned.Contract.Plan = &plan
		h.occ.pinned.Reviews[0].PlanSHA256 = ptr(fmt.Sprintf("%x", sha256.Sum256([]byte("v1"))))
		h.occ.beforeCommit = func(o worktree.CommitBranchReviewOptions) error {
			if o.GateOnlyRefresh {
				if remove {
					if err := os.Remove(plan); err != nil {
						t.Fatal(err)
					}
				} else {
					writeTestFile(t, plan, "v2")
				}
				return vocab.NewError("review", "BRANCH_REVIEW_PLAN_CHANGED", "")
			}
			return nil
		}
		out, err := h.engine.RunReview(h.req)
		if remove {
			requireDomain(t, err, "SOURCE_FILE_NOT_FOUND", 2)
			if h.runner.calls != 0 || h.occ.commits != 1 {
				t.Fatal("missing plan still reviewed")
			}
		} else {
			if err != nil || out.ToDict()["review_mode"] != trunkFinal || out.ToDict()["plan_sha256"] != fmt.Sprintf("%x", sha256.Sum256([]byte("v2"))) || h.runner.calls != 1 || h.occ.commits != 2 {
				t.Fatalf("wrong widened review: %v %v", out.ToDict(), err)
			}
		}
		if h.occ.calls != 1 {
			t.Fatal("gate rerun during plan drift")
		}
	}
	for _, remove := range []bool{false, true} {
		h := harness(t)
		plan := filepath.Join(h.req.Repo, "plan")
		writeTestFile(t, plan, "v1")
		h.occ.pinned.Contract.Plan = &plan
		h.runner.action = func() {
			if remove {
				if err := os.Remove(plan); err != nil {
					t.Fatal(err)
				}
			} else {
				writeTestFile(t, plan, "v2")
			}
		}
		_, err := h.engine.RunReview(h.req)
		if remove {
			requireDomain(t, err, "SOURCE_FILE_NOT_FOUND", 2)
		} else {
			requireDomain(t, err, "BRANCH_REVIEW_PLAN_CHANGED", 1)
		}
		if h.events != 1 || h.occ.commits != 0 {
			t.Fatal("published stale review")
		}
	}
}

func TestReviewHotspot(t *testing.T) {
	h := harness(t)
	h.event = ""
	limits := reviewpolicy.GetReviewPolicy().Preflight.HotspotAdvisory
	h.occ.pinned.ChangedFiles = []string{"boxes/large.py"}
	writeTestFile(t, filepath.Join(h.occ.pinned.SandboxCWD, "boxes/large.py"), strings.Repeat("# sample\n", limits.MaxFileLines+1))
	out, err := h.engine.RunReview(h.req)
	if err != nil {
		t.Fatal(err)
	}
	notices := out.ToDict()["hotspot_advisories"].([]string)
	if len(notices) != 1 || !strings.Contains(notices[0], fmt.Sprintf("%d lines", limits.MaxFileLines+1)) || !strings.Contains(h.runner.request.Prompt, notices[0]) || out.ToDict()["preflight_event_id"] != nil {
		t.Fatalf("notices %v", notices)
	}
}

func TestReviewExecutionFailures(t *testing.T) {
	failure := errors.New("port failed")
	for _, tc := range []struct {
		name         string
		change       func(*reviewHarness)
		turns, stops int
	}{
		{"open", func(h *reviewHarness) { h.occ.openErr = failure }, 0, 0},
		{"gate", func(h *reviewHarness) { h.occ.err = failure }, 0, 0},
		{"cow", func(h *reviewHarness) { h.occ.cowErr = failure }, 0, 0},
		{"runner", func(h *reviewHarness) { h.runner.err = failure }, 1, 0},
		{"event", func(h *reviewHarness) { h.eventErr = failure }, 1, 1},
		{"archive", func(h *reviewHarness) { h.occ.commitErr = failure }, 1, 1},
		{"close", func(h *reviewHarness) { h.occ.closeErr = failure }, 1, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h := harness(t)
			tc.change(h)
			_, err := h.engine.RunReview(h.req)
			if !errors.Is(err, failure) || h.runner.calls != tc.turns || h.occ.stops != tc.stops || h.occ.releases != tc.turns {
				t.Fatalf("%s: %v turns=%d stopped=%d released=%d", tc.name, err, h.runner.calls, h.occ.stops, h.occ.releases)
			}
		})
	}
}

func TestReviewSchemaAndArchives(t *testing.T) {
	for _, tc := range []struct{ name, code string }{
		{"missing_prompt", ""}, {"missing_schema", ""}, {"duplicates", "DUPLICATE_KEY"}, {"not_object", "INVALID_SCHEMA"}, {"nonfinite", "INVALID_JSON"}, {"inexact_prompt", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h := harness(t)
			schema := filepath.Join(h.req.Repo, schemaAsset)
			switch tc.name {
			case "missing_prompt":
				if err := os.Remove(filepath.Join(h.req.Repo, promptAsset)); err != nil {
					t.Fatal(err)
				}
			case "missing_schema":
				if err := os.Remove(schema); err != nil {
					t.Fatal(err)
				}
			case "duplicates":
				writeTestFile(t, schema, `{"x":1,"x":2}`)
			case "not_object":
				writeTestFile(t, schema, "[]")
			case "nonfinite":
				writeTestFile(t, schema, `{"x":1e999}`)
			case "inexact_prompt":
				h.occ.pinned.DiffStat = "invalid\xff"
			}
			_, err := h.engine.RunReview(h.req)
			if err == nil || h.runner.calls != 0 || h.occ.cows != 0 || h.occ.closes != 1 {
				t.Fatalf("missing template rejection: %v", err)
			}
			if tc.code != "" {
				exit := 2
				if tc.code == "INVALID_SCHEMA" {
					exit = 1
				}
				requireDomain(t, err, tc.code, exit)
			}
		})
	}
	h := harness(t)
	h.history(t, true)
	writeTestFile(t, *h.occ.pinned.PriorReview, "{}")
	h.occ.pinned.PriorReview = nil
	out, err := h.engine.RunReview(h.req)
	if err != nil || out.ToDict()["review_mode"] != trunkFinal || strings.Contains(h.runner.request.Prompt, "prior.json") {
		t.Fatalf("bad archive reused: %v", err)
	}
	h = harness(t)
	h.req.PriorReview = ptr(filepath.Join(h.req.Repo, "missing"))
	_, err = h.engine.RunReview(h.req)
	requireDomain(t, err, "SOURCE_FILE_NOT_FOUND", 2)
	h = harness(t)
	h.runner.result.RawText = "{}"
	_, err = h.engine.RunReview(h.req)
	requireDomain(t, err, "INVALID_REVIEW_REPORT", 1)
	if h.occ.commits != 0 || h.occ.stops != 1 {
		t.Fatal("bad report archived or checkout leaked")
	}
}

func TestReviewResolvedWorkingDirectory(t *testing.T) {
	h := harness(t)
	dir := t.TempDir()
	link := filepath.Join(h.req.Repo, "linked")
	if err := os.Symlink(dir, link); err != nil {
		t.Fatal(err)
	}
	t.Chdir(link)
	if _, err := h.engine.RunReview(h.req); err != nil || h.guard.cwd != dir {
		t.Fatalf("unexpected working directory: %s %v", h.guard.cwd, err)
	}
}
