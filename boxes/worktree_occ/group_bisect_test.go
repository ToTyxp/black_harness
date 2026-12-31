package worktree_occ

import (
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"slices"
	"testing"
)

func TestGroupBisectContract(t *testing.T) {
	repo, head := verifyRepo(t)
	data, err := os.ReadFile("../../tests/fixtures/occbisect.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Command, Tail, Class string
			Local                bool
			Exit                 int
			Paths                []any
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatalf("fixture %v", err)
	}
	for _, c := range fixture.Cases {
		group := []GroupCandidate{{SliceID: "slice", LeaseID: "lease", SourceOID: head, VerifyCmd: c.Command, LandedOID: head, LocalOK: c.Local}}
		result, err := EvaluateGroup(repo, head, head, nil, nil, group)
		if err != nil {
			t.Fatal(err)
		}
		evidence := result.FailedResult
		if c.Class == "" {
			if len(result.Healthy) != 1 || result.Failed != nil {
				t.Fatalf("expected healthy result %+v", result)
			}
			evidence = result.GroupResults["slice"].(map[string]any)
			if evidence["output_tail"] != c.Tail {
				t.Errorf("tail: %#v", evidence)
			}
		} else if result.Failed == nil || result.Failed.SliceID != "slice" || result.Attribution["failure_class"] != c.Class || result.Attribution["tree_oid"] != head || result.Attribution["failed_cmd"] != c.Command {
			t.Fatalf("bad attribution %+v", result)
		}
		if evidence["exit_code"] != c.Exit || evidence["command"] != c.Command || !slices.Equal(evidence["matched_repo_paths"].([]any), c.Paths) {
			t.Errorf("wrong result %v", evidence)
		}
	}
}

type bisectScript struct {
	failures    map[GroupProof]string
	verifyErrAt string
	replayErr   error
	checked     []GroupProof
}

func (s *bisectScript) run(_ string, oid string, commands []string, _ *int) (map[string]worktree.VerifyResult, error) {
	if oid == s.verifyErrAt {
		return nil, os.ErrPermission
	}
	result := map[string]worktree.VerifyResult{}
	for _, cmd := range commands {
		k := GroupProof{oid, cmd}
		s.checked = append(s.checked, k)
		reason := s.failures[k]
		code := 0
		if reason == "VERIFY_NONZERO_EXIT" || reason == "post_nonzero" {
			code = 7
		}
		if reason == "post_nonzero" {
			reason = "VERIFY_POSTCHECK_FAILED"
		}
		result[cmd] = worktree.VerifyResult{Command: cmd, OK: reason == "", Reason: reason, OutputTail: oid, ExitCode: code}
	}
	return result, nil
}

func (s *bisectScript) evaluator(n int) *groupEvaluation {
	g := &groupEvaluation{tip: "tip", base: "base", passed: map[GroupProof]bool{}, verify: s.run,
		replay: func(string, string, string, string, map[string]any) (string, error) { return "probe", s.replayErr }}
	for i := 1; i <= n; i++ {
		g.group = append(g.group, GroupCandidate{SliceID: fmt.Sprint(i), VerifyCmd: fmt.Sprintf("v%d", i), SourceOID: fmt.Sprintf("s%d", i), LandedOID: fmt.Sprintf("t%d", i)})
	}
	return g
}

func TestGroupBisectPrefixAndMemo(t *testing.T) {
	s := &bisectScript{}
	e := s.evaluator(0)
	if out, err := e.evaluate(); err != nil || out.Failed != nil || len(s.checked) != 0 {
		t.Fatalf("empty group %+v %v", out, err)
	}
	e = s.evaluator(4)
	e.prior = []GroupObligation{{"old", "z"}, {"old", "z"}}
	out, err := e.evaluate()
	if err != nil || len(out.Healthy) != 4 || len(s.checked) != 5 || !slices.Equal(out.VerifiedPriorCommands, []string{"z"}) || s.checked[0] != (GroupProof{"t4", "v1"}) {
		t.Fatalf("terminal %v %+v %v", s.checked, out, err)
	}
	if _, err := e.prefix(4); err != nil || len(s.checked) != 5 {
		t.Error("identical proof ran twice")
	}
	s = &bisectScript{failures: map[GroupProof]string{{"t4", "v3"}: "VERIFY_NONZERO_EXIT", {"t3", "v3"}: "VERIFY_NONZERO_EXIT"}}
	e = s.evaluator(4)
	out, err = e.evaluate()
	if err != nil || len(out.Healthy) != 2 || out.Failed.SliceID != "3" || out.Attribution["failure_class"] != "multi_candidate_interaction" || out.GroupResults["1"].(map[string]any)["output_tail"] != "t2" {
		t.Fatalf("prefix %+v %v", out, err)
	}
	for _, bad := range []string{"t4", "t2", "probe"} {
		s.verifyErrAt = bad
		if _, err := e.evaluate(); !errors.Is(err, os.ErrPermission) {
			t.Errorf("failure at %s: %v", bad, err)
		}
	}
}

func TestGroupBisectBaseline(t *testing.T) {
	empty := (&bisectScript{}).evaluator(0)
	empty.prior = []GroupObligation{{"old", "git ls-files"}}
	if out, err := empty.evaluate(); err != nil || !slices.Equal(out.VerifiedPriorCommands, []string{"git ls-files"}) {
		t.Fatalf("empty group prior: %v %v", out, err)
	}
	empty.verify = (&bisectScript{failures: map[GroupProof]string{{"tip", "git ls-files"}: "VERIFY_NONZERO_EXIT"}}).run
	if _, err := empty.evaluate(); err == nil {
		t.Error("empty group consumed a failing prior command")
	}
	for _, tc := range []struct {
		tree, base string
		passed     bool
		want       string
	}{
		{"VERIFY_NONZERO_EXIT", "", false, "regression_obligation"},
		{"VERIFY_NONZERO_EXIT", "VERIFY_NONZERO_EXIT", false, "BASELINE_VERIFY_FAILED"},
		{"VERIFY_NONZERO_EXIT", "VERIFY_NONZERO_EXIT", true, "nondeterministic_command"},
		{"VERIFY_NONZERO_EXIT", "VERIFY_SETUP_FAILED", false, ""},
		{"VERIFY_SETUP_FAILED", "", false, ""},
		{"post_nonzero", "VERIFY_NONZERO_EXIT", false, "BASELINE_VERIFY_FAILED"},
		{"post_nonzero", "", false, ""},
		{"VERIFY_NONZERO_EXIT", "error", false, "error"},
	} {
		s := &bisectScript{failures: map[GroupProof]string{{"t1", "prior"}: tc.tree, {"tip", "prior"}: tc.base}}
		if tc.base == "error" {
			s.verifyErrAt = "tip"
		}
		e := s.evaluator(1)
		e.prior = []GroupObligation{{"old", "prior"}, {"old", "prior"}}
		e.passed[GroupProof{"tip", "prior"}] = tc.passed
		out, err := e.evaluate()
		switch tc.want {
		case "error":
			if !errors.Is(err, os.ErrPermission) {
				t.Errorf("baseline output: %v", err)
			}
		case "BASELINE_VERIFY_FAILED":
			var failure *vocab.BbxError
			if !errors.As(err, &failure) || failure.Code != tc.want || failure.Message != "tip prior\ntip" {
				t.Errorf("baseline %v", err)
			}
		case "":
			if err != nil || out.Attribution != nil || out.Failed == nil {
				t.Errorf("incomplete %+v %v", out, err)
			}
		default:
			if err != nil || out.Attribution["failure_class"] != tc.want || e.passed[GroupProof{"tip", "prior"}] != tc.passed {
				t.Errorf("%+v got %+v %v", tc, out, err)
			}
		}
	}
}

func TestGroupBisectProbe(t *testing.T) {
	for _, tc := range []struct {
		terminal, probe, reason, expected string
		passed                            bool
	}{
		{"v2", "v2", "VERIFY_NONZERO_EXIT", "interaction_failure", false},
		{"v2", "v2", "VERIFY_NONZERO_EXIT", "nondeterministic_command", true},
		{"v1", "prior", "VERIFY_NONZERO_EXIT", "regression_obligation", false},
		{"v2", "prior", "VERIFY_NONZERO_EXIT", "inconclusive_attribution", false},
		{"v2", "v2", "VERIFY_EXECUTION_FAILED", "inconclusive_attribution", false},
		{"v2", "BATCH_CONFLICT", "", "inconclusive_attribution", false},
		{"v2", "EMPTY_DELTA", "", "inconclusive_attribution", false},
		{"v2", "error", "", "error", false},
	} {
		s := &bisectScript{failures: map[GroupProof]string{{"t2", tc.terminal}: "VERIFY_NONZERO_EXIT", {"probe", tc.probe}: tc.reason}}
		if tc.reason == "" {
			s.replayErr = vocab.NewError("land", tc.probe, "conflict")
		}
		e := s.evaluator(2)
		e.prior = []GroupObligation{{"earlier", "prior"}}
		e.passed[GroupProof{"probe", tc.probe}] = tc.passed
		out, err := e.evaluate()
		if tc.expected == "error" {
			if !errors.Is(err, s.replayErr) {
				t.Errorf("replay %v", err)
			}
			continue
		}
		if err != nil || out.Attribution["failure_class"] != tc.expected || out.Failed.SliceID != "2" {
			t.Fatalf("%+v: %+v %v", tc, out, err)
		}
		if tc.expected == "inconclusive_attribution" && tc.reason != "" {
			probe := out.Attribution["probe_failure"].(map[string]any)
			if probe["failed_cmd"] != tc.probe || probe["tree_oid"] != "probe" || out.FailedResult["command"] != tc.terminal {
				t.Errorf("lost crossed evidence %+v", out)
			}
		}
		if tc.expected == "regression_obligation" && !slices.Equal(out.Attribution["contributing_slices"].([]any), []any{"1", "2"}) {
			t.Error("incorrect prior ownership")
		}
	}
}
