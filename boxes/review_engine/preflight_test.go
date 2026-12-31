package reviewengine

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/policies/reviewpolicy"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func ptr[T any](x T) *T { return &x }

func reviewSnapshot(root string) worktree.BranchReviewSnapshot {
	contract := snapshot.DefaultBranchContract()
	contract.Gate = "make check"
	contract.Goal = "Deliver feature"
	contract.Protect = []string{"locked/**"}
	return worktree.BranchReviewSnapshot{Branch: "feat/tree", TargetRef: "refs/heads/feat/tree", ChildWT: filepath.Join(root, "child"),
		SandboxCWD: filepath.Join(root, "cow"), InstanceID: "instance", ContractVersion: 2, Contract: contract,
		HeadSHA: vocab.CommitOID(strings.Repeat("c", 40)), MainBaseSHA: vocab.CommitOID(strings.Repeat("a", 40)),
		BaseRef: vocab.MainRef, DiffStat: "2 files changed", ChangedFiles: []string{"a.py", "b.py"}}
}

func mergedChild(id string, files ...string) worktree.MergedChildRecord {
	return worktree.MergedChildRecord{ChildRef: vocab.BranchRef("refs/heads/feat/tree--" + id), InstanceID: id,
		VerifiedSHA: vocab.CommitOID(strings.Repeat("b", 40)), ParentBefore: vocab.CommitOID(strings.Repeat("a", 40)),
		ParentAfter: vocab.CommitOID(strings.Repeat("c", 40)), ChangedFiles: files}
}

type testGate struct {
	worktree.WorktreeOccPort
	calls             int
	result            worktree.VerifyResult
	err               error
	checkout, command string
	policy            reviewpolicy.GateExecutionPolicy
}

func (g *testGate) VerifyCheckout(path, cmd string, p *reviewpolicy.GateExecutionPolicy) (worktree.VerifyResult, error) {
	g.calls++
	g.checkout, g.command, g.policy = path, cmd, *p
	return g.result, g.err
}

func equalWire(t *testing.T, got any, want map[string]any) {
	t.Helper()
	raw, err := json.Marshal(got)
	if err != nil {
		t.Fatal(err)
	}
	var decoded map[string]any
	if err := json.Unmarshal(raw, &decoded); err != nil || !reflect.DeepEqual(decoded, want) {
		t.Fatalf("got %s, want %v, %v", raw, want, err)
	}
}

func normalizeGateTime(t *testing.T, values map[string]any) {
	t.Helper()
	if raw, ok := values["preflight_gate_ms"]; ok {
		ms, valid := raw.(int)
		if !valid || ms < 0 {
			t.Fatalf("invalid gate duration %v", raw)
		}
		if gate, ok := values["gate_verified"].(map[string]any); ok {
			if gate["duration_ms"] != ms {
				t.Fatal("inconsistent gate timing")
			}
			gate["duration_ms"] = 0
		}
		values["preflight_gate_ms"] = 0
	}
}

func TestReviewPreflight(t *testing.T) {
	type sample struct {
		Name   string
		Result map[string]any
	}
	p := reviewpolicy.GetReviewPolicy()
	for _, tc := range samples[sample](t, "review_preflight") {
		t.Run(tc.Name, func(t *testing.T) {
			r := reviewSnapshot(t.TempDir())
			occ := &testGate{result: worktree.VerifyResult{OK: true, Command: r.Contract.Gate}}
			switch tc.Name {
			case "clean":
			case "protected":
				r.ChangedFiles = []string{"locked/a.py", "b.py"}
			case "metadata":
				r.ChangedFiles = []string{".git/config"}
			case "conflict":
				r.DiffCheck.ConflictMarkers = []string{"a.py:7"}
			case "warning":
				r.DiffCheck.WhitespaceWarnings = []string{"a.py:1"}
			case "attribution":
				r.MergedChildren = []worktree.MergedChildRecord{mergedChild("z", "b.py", "a.py"), mergedChild("a", "a.py"), mergedChild("b", "b.py")}
				occ.result = worktree.VerifyResult{Command: r.Contract.Gate, ExitCode: 9, OutputTail: "failed", Reason: "FAILED", MatchedRepoPaths: []string{"a.py", "b.py", "a.py"}}
			case "failed_zero":
				occ.result = worktree.VerifyResult{Command: r.Contract.Gate, Reason: "empty", Vacuous: true}
			default:
				t.Fatal(tc.Name)
			}
			checks, err := Preflight(occ, r, r.Contract.Gate, nil, p)
			if err != nil {
				t.Fatal(err)
			}
			data := checks.ToDict()
			normalizeGateTime(t, data)
			equalWire(t, data, tc.Result)
			_, ran := tc.Result["preflight_gate_ms"]
			if !ran && occ.calls != 0 || ran && (occ.calls != 1 || occ.checkout != r.SandboxCWD || occ.command != r.Contract.Gate || occ.policy != p.Preflight.GateExecution) {
				t.Fatalf("wrong gate invocation %+v", occ)
			}
		})
	}
}

func TestPreflightPriorities(t *testing.T) {
	p := reviewpolicy.GetReviewPolicy()
	r := reviewSnapshot(t.TempDir())
	occ := &testGate{result: worktree.VerifyResult{OK: true}}
	invalid := r
	invalid.InstanceID = ""
	_, err := Preflight(occ, invalid, "gate", nil, p)
	requireDomain(t, err, "INVALID_REVIEW_SNAPSHOT", 1)
	_, err = Preflight(occ, r, "gate", []string{"../other"}, p)
	requireDomain(t, err, "INVALID_ARGUMENTS", 2)
	invalid = r
	invalid.ChangedFiles = []string{"../bad"}
	_, err = Preflight(occ, invalid, "gate", nil, p)
	requireDomain(t, err, "INVALID_ARGUMENTS", 2)
	r.DiffCheck.ConflictMarkers = []string{"other:1"}
	r.ChangedFiles = []string{"LOCKED/old", "cafe\u0301/x/y.py", "docs/readme", "free"}
	check, err := Preflight(occ, r, "gate", []string{"Café/**/*.py", "docs/"}, p)
	if err != nil || !slices.Equal(check.Details()["violations"].([]string), r.ChangedFiles[:3]) {
		t.Fatalf("wrong endpoints %v: %v", check.ToDict(), err)
	}
	p.Preflight.ProtectViolation = "warn"
	p.Preflight.ConflictMarkers = "warn"
	r.ChangedFiles = []string{"e.py", "É.py", "s.py", "ß.py", ".jj/repo"}
	check, err = Preflight(occ, r, "gate", []string{"[éß].py"}, p)
	if err != nil || !slices.Equal(check.Details()["violations"].([]string), []string{"É.py", "ß.py", ".jj/repo"}) {
		t.Fatalf("metadata did not block: %v %v", check.ToDict(), err)
	}
	r.ChangedFiles = []string{"locked/a"}
	p.Preflight.WhitespaceIssues = "block"
	r.DiffCheck.WhitespaceWarnings = make([]string, reviewpolicy.MaxPreflightWhitespaceWarnings+1)
	check, err = Preflight(occ, r, "gate", nil, p)
	if err != nil || check.OK || check.Details()["whitespace_warnings_truncated"] != true || len(check.Details()["whitespace_warnings"].([]string)) != reviewpolicy.MaxPreflightWhitespaceWarnings || occ.calls != 0 {
		t.Fatalf("unexpected warning outcome: %v %v", check.ToDict(), err)
	}
	p.Preflight.WhitespaceIssues = "warn"
	check, err = Preflight(occ, r, "make check-fast", []string{"locked/**", "src/**"}, p)
	if err != nil || !check.OK || check.Details()["gate_verified"].(map[string]any)["full_suite_verified"] != false || !slices.Equal(check.Details()["protect_check"].(map[string]any)["protect"].([]string), []string{"locked/**", "src/**"}) {
		t.Fatalf("nonblocking: %v %v", check.ToDict(), err)
	}
	occ.err = os.ErrClosed
	if _, err := Preflight(occ, r, "gate", nil, p); !errors.Is(err, occ.err) {
		t.Fatalf("lost gate failure %v", err)
	}
	occ.err = nil
	occ.result.ExitCode = -9
	occ.result.MatchedRepoPaths = []string{"a.py"}
	r.MergedChildren = []worktree.MergedChildRecord{mergedChild("a", "a.py"), mergedChild("b", "b.py")}
	check, err = Preflight(occ, r, "gate", nil, p)
	if err != nil || check.ExitCode != -9 || check.Details()["child_attribution"].(map[string]any)["status"] != "exact" {
		t.Fatalf("exit or attribution: %v %v", check.ToDict(), err)
	}
}
