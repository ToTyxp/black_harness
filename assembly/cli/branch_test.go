package cli

import (
	"errors"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

type branchPorts struct {
	worktree.WorktreeOccPort
	guard.SecurityGuardPort
	ledger.FactLedgerPort
	calls                       []string
	pathFailure, verifyFailure  *string
	configureErr, lookupErr     error
	repo, branch, gate          string
	plan                        any
	contract                    worktree.BranchContract
	options                     worktree.BranchConfigureOptions
	registration                ledger.FactEventInput
	status                      *guard.BranchWorktreeStatus
	invalidSnapshot, withReview bool
}

func (p *branchPorts) runtime() *container.RuntimeContainer {
	return &container.RuntimeContainer{Guard: p, OCC: p, Ledger: p}
}
func (p *branchPorts) ValidateBBXPaths(phase string, values map[string]any, cwd string, child *string, review bool) (*string, error) {
	p.calls = append(p.calls, phase+":paths")
	p.repo, p.plan = values["repo"].(string), values["plan"]
	return p.pathFailure, nil
}
func (p *branchPorts) ValidateVerifyCommand(command, cwd string) (*string, error) {
	p.calls = append(p.calls, "gate")
	p.gate = command
	if cwd != p.repo {
		return nil, errors.New("wrong gate directory")
	}
	return p.verifyFailure, nil
}
func (p *branchPorts) BranchConfigure(repo, branch string, contract worktree.BranchContract, options worktree.BranchConfigureOptions) (worktree.BranchInstanceSnapshot, error) {
	p.calls = append(p.calls, "configure")
	p.branch, p.contract, p.options = branch, contract, options
	snap := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef("refs/heads/"+branch), "inst_1")
	if repo != p.repo {
		return snap, errors.New("wrong repository")
	}
	if options.Coordinator != nil {
		snap.Coordinator = *options.Coordinator
	}
	snap.Contract = contract
	verified, version := vocab.CommitOID(strings.Repeat("a", 40)), 3
	snap.ContractVersion = version
	snap.GateVerifiedSHA = &verified
	snap.GateVerifiedContractVersion = &version
	if p.invalidSnapshot {
		n := math.NaN()
		snap.Contract.DeadlineTS = &n
	}
	if p.withReview {
		snap.TargetRef = "refs/heads/normalized"
		snap.Reviews = []snapshot.BranchReviewRecord{{Round: 3, Verdict: "PASS", ReviewedSHA: verified}}
		snap.MergedChildren = []snapshot.MergedChildRecord{{ChildRef: "refs/heads/child", ChangedFiles: []string{"src/a"}}}
	}
	return snap, p.configureErr
}
func (p *branchPorts) AppendEvent(event ledger.FactEventInput) (vocab.EventID, error) {
	p.calls = append(p.calls, "register")
	p.registration = event
	return "event", nil
}
func (p *branchPorts) ResolveChildWorktree(repo, branch string) (*guard.BranchWorktreeStatus, error) {
	p.calls = append(p.calls, "resolve")
	if repo != p.repo || branch != p.branch {
		return nil, errors.New("wrong branch identity")
	}
	return p.status, p.lookupErr
}

func branchArgs(t *testing.T, flags ...string) grammar.Namespace {
	t.Helper()
	base := []string{"bbx", "branch", ".", "--branch", "feature", "--gate", "go test ./..."}
	parsed, err := grammar.Parse(append(base, flags...))
	if err != nil {
		t.Fatal(err)
	}
	args, err := grammar.DecodeNamespace(parsed)
	if err != nil {
		t.Fatal(err)
	}
	return args
}

func TestBranchHandlerContract(t *testing.T) {
	for _, raw := range sliceFixture(t, "clibranch")["cases"].([]any) {
		sample := raw.(sliceRecord)
		inputs := sample["options"].(sliceRecord)
		flags := []string{"--goal", inputs["goal"].(string)}
		p := &branchPorts{}
		if inputs["reset"] == true {
			flags = append(flags, "--reset", "--protect", `["src/**","docs/"]`)
			for _, key := range []string{"max_effort", "max_attempts", "max_parallel", "deadline_ts", "frozen_model", "base", "coordinator"} {
				flags = append(flags, "--"+strings.ReplaceAll(key, "_", "-"), inputs[key].(string))
			}
			child := guard.NewBranchWorktreeStatus("tree", true)
			p.status = &child
		}
		args := branchArgs(t, flags...)
		got, code, err := HandleBranch(p.runtime(), args)
		if err != nil || code != sample["exit"] || !reflect.DeepEqual(got, sample["receipt"]) {
			t.Fatalf("branch = %#v status %d err %v, expected %#v", got, code, err, sample["receipt"])
		}
		var coordinator any
		if p.options.Coordinator != nil {
			coordinator = *p.options.Coordinator
		}
		options := sliceRecord{"reset": p.options.Reset, "base_specified": *p.options.BaseSpecified, "coordinator": coordinator}
		if !reflect.DeepEqual(options, sample["configure"]) {
			t.Errorf("configuration: %v", options)
		}
		if p.plan != nil || p.gate != "go test ./..." || p.branch != "feature" || p.registration.Action != "other_tool" || p.registration.Repo != args.Values["repo"] {
			t.Fatalf("wrong handoff %+v", p)
		}
		if !slices.Equal(p.calls, []string{"branch:paths", "gate", "configure", "register", "resolve"}) {
			t.Errorf("wrong order %v", p.calls)
		}
	}
}

func TestBranchHandlerHandoff(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Chdir(home)
	brain := container.AGYBrainDir()
	if !strings.HasPrefix(brain, home+string(filepath.Separator)) {
		t.Fatal("session not isolated")
	}
	dir := filepath.Join(brain, "00000000-0000-4000-8000-000000000001")
	if err := os.MkdirAll(dir, 0700); err != nil {
		t.Fatal(err)
	}
	plan := filepath.Join(dir, "plan.md")
	if err := os.WriteFile(plan, []byte("source"), 0600); err != nil {
		t.Fatal(err)
	}
	rel, err := filepath.Rel(home, plan)
	if err != nil {
		t.Fatal(err)
	}
	args := branchArgs(t, "--plan", rel, "--protect", `["src/**"]`)
	p := &branchPorts{withReview: true}
	got, code, err := HandleBranch(p.runtime(), args)
	if err != nil || code != 0 {
		t.Fatal(code, err)
	}
	if p.plan != rel || *p.contract.Plan != plan || *p.contract.AgySessionDir != dir || got["branch"] != "normalized" {
		t.Fatalf("paths or projected branch: %+v %v", p, got)
	}
	if got["reviews"].([]any)[0].(sliceRecord)["verdict"] != "PASS" || got["merged_children"].([]any)[0].(sliceRecord)["child_ref"] != "refs/heads/child" {
		t.Fatal("nested evidence discarded")
	}
	p.contract.Protect[0] = "changed"
	if args.Values["protect"].([]string)[0] != "src/**" || got["contract"].(sliceRecord)["protect"].([]any)[0] != "src/**" {
		t.Fatal("protection was not frozen")
	}
}

func TestBranchHandlerBoundaries(t *testing.T) {
	deny := "denied"
	for _, tc := range []struct {
		name, value, phase, code string
		path, verify             *string
	}{
		{"plan", "missing", "branch", "HOST_PATH_DISALLOWED", &deny, nil},
		{"plan", "missing", "branch", "VERIFY_CMD_DISALLOWED", nil, &deny},
		{"plan", "missing", "branch", "SOURCE_FILE_NOT_FOUND", nil, nil},
		{"plan", "", "branch", "SOURCE_FILE_NOT_FOUND", nil, nil},
		{"agy_session", "", "cli", "AGY_SESSION_NOT_FOUND", nil, nil},
		{"frozen_model", " \t", "cli", "INVALID_ARGUMENTS", nil, nil},
		{"max_attempts", "0", "cli", "INVALID_ARGUMENTS", nil, nil},
		{"max_parallel", "-2", "cli", "INVALID_ARGUMENTS", nil, nil},
		{"deadline_ts", "NaN", "cli", "INVALID_ARGUMENTS", nil, nil},
	} {
		args := branchArgs(t, "--goal", "work")
		args.Values[tc.name] = tc.value
		p := &branchPorts{pathFailure: tc.path, verifyFailure: tc.verify}
		_, _, err := HandleBranch(p.runtime(), args)
		assertSliceError(t, err, tc.phase, tc.code)
		if slices.Contains(p.calls, "configure") {
			t.Fatalf("%s wrote before approval", tc.name)
		}
	}
	cause := errors.New("OCC unavailable")
	for _, p := range []*branchPorts{{configureErr: cause}, {lookupErr: cause}} {
		_, _, err := HandleBranch(p.runtime(), branchArgs(t, "--goal", "work"))
		if !errors.Is(err, cause) || slices.Contains(p.calls, "register") != (p.configureErr == nil) {
			t.Fatalf("failure %v calls %v", err, p.calls)
		}
	}
	if _, _, err := HandleBranch((&branchPorts{invalidSnapshot: true}).runtime(), branchArgs(t, "--goal", "work")); err == nil {
		t.Fatal("invalid snapshot emitted")
	}
}
