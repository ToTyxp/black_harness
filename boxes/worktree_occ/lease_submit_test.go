package worktree_occ

import (
	"encoding/json"
	"errors"
	"math"
	"os"
	"reflect"
	"strings"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func submitExample(t *testing.T) (*WorktreeOccEngine, string, *State, worktree.SubmitOptions) {
	t.Helper()
	repo, git := delegationRepo(t)
	git("branch", "feat/topic")
	cfg := t.TempDir()
	e := &WorktreeOccEngine{ConfigDir: cfg, Rounds: NewSliceRounds(nil, nil, nil, cfg, nil)}
	_, s, err := e.repository(repo)
	leaseOK(t, err)
	instance := snapshot.NewBranchInstanceSnapshot("refs/heads/feat/topic", "inst_live")
	instance.Contract.Goal = "write one file"
	leaseOK(t, SaveBranchSnapshot(s, instance, SaveSnapshotOptions{}))
	f, err := ReadJSON("../../tests/fixtures/occsubmit.json")
	leaseOK(t, err)
	row := leaseObject(leaseObject(leaseList(f["cases"])[0])["slice"])
	row["read_pins"] = []any{}
	rid := "run"
	opts := worktree.SubmitOptions{Branch: "topic", RequestID: "R", RunID: &rid, Slices: []map[string]any{row}}
	return e, repo, s, opts
}

func TestOCCSubmit(t *testing.T) {
	e, repo, s, opts := submitExample(t)
	f, err := ReadJSON("../../tests/fixtures/occsubmit.json")
	leaseOK(t, err)
	cases := leaseList(f["cases"])
	if len(cases) != 2 {
		t.Fatal("missing submit samples")
	}
	for _, raw := range cases {
		c := leaseObject(raw)
		example := opts
		example.Slices = []map[string]any{leaseObject(c["slice"])}
		if x, ok := c["model"].(string); ok {
			example.Model = &x
		}
		if x, ok := c["effort"].(string); ok {
			example.Effort = &x
		}
		if x, ok := c["budget"].(int); ok {
			limit := vocab.IntegerOf(x)
			example.MaxAttempts = &limit
		}
		got, err := submitFingerprint("refs/heads/feat/topic", example)
		if err != nil || got != c["digest"] {
			t.Fatal(got, err)
		}
	}
	got, err := e.Submit(repo, opts)
	if err != nil || !got.OK || got.Replayed || len(got.Tickets) != 1 || got.Tickets[0].State != "ACTIVE" {
		t.Fatalf("first admission: %#v, %#v", got, err)
	}
	if err := got.Validate(); err != nil {
		t.Fatal(err)
	}
	if _, ok := opts.Slices[0]["read_pins"]; !ok {
		t.Fatal("modified input")
	}
	stored, err := s.Run("run", true)
	leaseOK(t, err)
	if leaseObject(stored["request"])["request_id"] != "R" {
		t.Fatal("missing durable receipt")
	}
	replay, err := e.Submit(repo, opts)
	if err != nil || !replay.Replayed || !reflect.DeepEqual(got.Tickets, replay.Tickets) {
		t.Fatalf("replay mismatch %+v %#v", replay, err)
	}
	opts.Slices[0]["intent"] = "new"
	_, err = e.Submit(repo, opts)
	leaseCode(t, err, "REQUEST_CONFLICT")
}

func TestOCCSubmitRejections(t *testing.T) {
	e, repo, s, opts := submitExample(t)
	defaults := opts
	fail := func(opts worktree.SubmitOptions) {
		t.Helper()
		if _, err := e.Submit(repo, opts); err == nil {
			t.Fatalf("accepted %+v", opts)
		}
	}
	if _, err := e.Submit(repo+"/absent", opts); err == nil {
		t.Fatal("unknown repository")
	}
	opts.Branch = "../bad"
	fail(opts)
	opts = defaults
	opts.RequestID = " "
	fail(opts)
	opts = defaults
	opts.Slices = []map[string]any{nil}
	fail(opts)
	opts.Slices = []map[string]any{{"bad": math.NaN()}}
	fail(opts)
	opts = defaults
	id := "../wrong"
	opts.RunID = &id
	fail(opts)
	opts = defaults
	zero := vocab.IntegerOf(0)
	opts.MaxAttempts = &zero
	fail(opts)
	opts = defaults
	opts.Slices = []map[string]any{{}}
	fail(opts)
	opts = defaults
	opts.RunID = nil
	opts.Slices[0]["read_pins"] = []any{"no-such-file"}
	fail(opts)
	opts.Slices[0]["read_pins"] = []any{}
	opts.Branch = "missing"
	fail(opts)
	opts = defaults
	e.Rounds = NewSliceRounds(nil, &worktree.WorkerEvents{Preflight: func(repo, id string) (string, error) { return "", errors.New("denied") }}, nil, e.ConfigDir, nil)
	fail(opts)
	if _, err := s.Run("run", true); err == nil {
		t.Fatal("failure published run")
	}
	dir, err := s.Subdir(vocab.RunLocksSubdir, true)
	leaseOK(t, err)
	leaseOK(t, os.Chmod(dir, 0555))
	e.Rounds = NewSliceRounds(nil, nil, nil, e.ConfigDir, nil)
	fail(opts)
	leaseOK(t, os.Chmod(dir, 0700))
}

func TestOCCRegistration(t *testing.T) {
	e, repo, s, opts := submitExample(t)
	slices := opts.Slices
	opts.Slices = append(opts.Slices, opts.Slices[0])
	if _, _, err := submitInputs(repo, "run", opts); err == nil {
		t.Fatal("duplicate slice IDs accepted")
	}
	opts.Slices = slices
	manifest, inputs, err := submitInputs(repo, "run", opts)
	leaseOK(t, err)
	run, err := e.initRun(repo, s, "run", "refs/heads/feat/topic", "", manifest, false)
	leaseOK(t, err)
	run["instance_id"] = "wrong"
	if _, err := e.register(repo, s, run, inputs, opts, vocab.IntegerOf(1)); err == nil {
		t.Fatal("wrong instance")
	}
	run["instance_id"] = "inst_live"
	item := leaseObject(leaseObject(run["slices"])["one"])
	spec := leaseObject(item["spec"])
	verify := spec["verify_cmd"]
	spec["verify_cmd"] = ""
	_, err = e.register(repo, s, run, inputs, opts, vocab.IntegerOf(1))
	leaseCode(t, err, "SPEC_INCOMPLETE")
	spec["verify_cmd"] = verify
	scope := leaseObject(spec["scope"])
	patterns := scope["allowed"]
	scope["allowed"] = []any{"../bad"}
	_, err = e.register(repo, s, run, inputs, opts, vocab.IntegerOf(1))
	leaseCode(t, err, "INVALID_SCOPE")
	scope["allowed"] = patterns
	req := RoundRequest{State: s, Repo: repo, RunID: "run", SID: "one"}
	maximum := vocab.IntegerOf(1)
	contract := snapshot.DefaultBranchContract()
	contract.MaxAttempts = &maximum
	_, err = reserveTicket(req, run, item, inputs["one"], contract, "R", vocab.IntegerOf(2))
	leaseCode(t, err, "BUDGET_REJECTED")
	effort := "invalid"
	req.Effort = &effort
	if _, err := reserveTicket(req, run, item, inputs["one"], contract, "R", vocab.IntegerOf(1)); err == nil {
		t.Fatal("bad effort accepted")
	}
	req.Effort = nil
	// The recorded branch had no attempt cap when the run was prepared.
	_, err = reserveTicket(req, run, item, inputs["one"], contract, "R", vocab.IntegerOf(1))
	leaseCode(t, err, "BRANCH_BUDGET_CHANGED")
	spec["edits"] = []any{map[string]any{"op": "create", "path": "src/one.txt", "new": "x"}}
	if _, err := e.register(repo, s, run, inputs, opts, vocab.IntegerOf(1)); err != nil || item["preflight_reserved"] != false {
		t.Fatalf("inline reserved preflight: %#v", err)
	}
	opts.Branch = "topic--dep-x"
	if _, err := e.Submit(repo, opts); err == nil {
		t.Fatal("missing delegation accepted")
	}
	leaseOK(t, os.Symlink(s.Common, s.Root+"/"+vocab.RunLocksSubdir))
	if _, err := e.register(repo, s, run, inputs, opts, vocab.IntegerOf(1)); err == nil {
		t.Fatal("bad lease state accepted")
	}
	if _, err := e.Submit(repo, opts); err == nil {
		t.Fatal("broken run lock root accepted")
	}
	leaseOK(t, os.Rename(s.Root+"/"+vocab.PolicyLockFile, s.Root+"/old-policy"))
	leaseOK(t, os.Symlink(s.Common, s.Root+"/"+vocab.PolicyLockFile))
	if _, err := e.Submit(repo, opts); err == nil {
		t.Fatal("bad policy lock accepted")
	}
}

func TestOCCParallelLimit(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	run := map[string]any{"target_ref": "refs/heads/feat/topic", "branch_contract": map[string]any{"max_parallel": 1}}
	_, err := initialScopes(s, run, 2)
	leaseCode(t, err, "BUDGET_PARALLEL_EXCEEDED")
	leaseOK(t, os.Symlink(s.Common, s.Root))
	_, err = initialScopes(s, run, 1)
	leaseCode(t, err, "BAD_STATE_PATH")
}

// Inputs and digests are from the fixed reference's public submit/status
// methods. The request, including a wide numeric value, is frozen before the
// host receives a ticket. These calls stop at admission and never run a worker.
func TestOCCWideInlineSubmit(t *testing.T) {
	for _, tc := range []struct{ decimal, changed, digest string }{
		{"9223372036854775807", "9223372036854775808", "54e448b6b1868fdd8c11e8eb2ac5565130ce32b0220f5ac8f9629869af911bad"},
		{"9223372036854775808", "9223372036854775809", "f8263f1300fbcbe708efe71e7197d674e084b4fe843e8fd236197699101f08b5"},
		{"1" + strings.Repeat("0", 309), "1" + strings.Repeat("0", 308) + "1", "99de05bd99ae6cdc3a8eb04906fced5483b4d307722fc18b3eb4f52627a389e2"},
	} {
		repo, _ := delegationRepo(t)
		// The primary ref is explicit so local Git defaults cannot change the fixture.
		if current, err := Line(repo, "branch", "--show-current"); err != nil {
			t.Fatal(err)
		} else if current != "main" {
			_, err = Git(repo, "branch", "-m", "main")
			leaseOK(t, err)
		}
		e := NewWorktreeOccEngine(nil, EngineOptions{ConfigDir: t.TempDir()})
		limit, err := vocab.ParseInteger(tc.decimal)
		leaseOK(t, err)
		contract := snapshot.DefaultBranchContract()
		contract.Goal, contract.Gate = "one", "true"
		contract.MaxAttempts, contract.MaxParallel = &limit, &limit
		const branch = "feat/task"
		_, err = e.BranchConfigure(repo, branch, contract, worktree.BranchConfigureOptions{})
		leaseOK(t, err)
		id := "job"
		opts := worktree.SubmitOptions{Branch: branch, RequestID: "exact", RunID: &id, MaxAttempts: &limit, Slices: []map[string]any{{
			"slice_id": "direct", "scope": map[string]any{"allowed": []any{"result"}}, "verify_cmd": "test -s result", "intent": "Create result",
			"edits": []any{map[string]any{"op": "create", "path": "result", "new": "done\n"}},
		}}}
		first, err := e.Submit(repo, opts)
		leaseOK(t, err)
		if !first.OK || first.Replayed || len(first.Tickets) != 1 || first.Tickets[0].State != "ACTIVE" {
			t.Fatal(first)
		}
		replay, err := e.Submit(repo, opts)
		leaseOK(t, err)
		if !replay.Replayed || !reflect.DeepEqual(first.Tickets, replay.Tickets) {
			t.Fatal("replay changed ticket")
		}
		different, err := vocab.ParseInteger(tc.changed)
		leaseOK(t, err)
		opts.MaxAttempts = &different
		_, err = e.Submit(repo, opts)
		leaseCode(t, err, "REQUEST_CONFLICT")
		view, err := e.Status(repo, worktree.StatusOptions{RunID: &id})
		leaseOK(t, err)
		run := leaseObject(view["run"])
		item := leaseObject(leaseObject(run["slices"])["direct"])
		reservation := leaseObject(item["reservation"])
		var want any = json.Number(tc.decimal)
		if tc.decimal == "9223372036854775807" {
			want = int(9223372036854775807)
		}
		if leaseObject(run["request"])["sha256"] != tc.digest || reservation["max_attempts"] != want ||
			reservation["max_parallel"] != worktree.F3MaxParallelSlots || item["attempts_used"] != 0 {
			t.Fatalf("incorrect reservation, digest or usage: %v %v", run["request"], reservation)
		}
		job, err := freezeJob(repo, nil, run, item)
		leaseOK(t, err)
		if !job.inline || job.request.MaxAttempts != limit {
			t.Fatal("wide limit lost at handoff")
		}
	}
}
