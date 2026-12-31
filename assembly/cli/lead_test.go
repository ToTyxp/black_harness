package cli

import (
	"encoding/json"
	"errors"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"syscall"
	"testing"

	"bbx-go/assembly/container"
	"bbx-go/assembly/defaults"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/lead"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

type leadGuard struct {
	guard.SecurityGuardPort
	denial *string
}

func (g leadGuard) ValidateBBXPaths(command string, args map[string]any, cwd string, child *string, archive bool) (*string, error) {
	if command != "lead" || args["repo"] != "/repo" || len(args) != 1 {
		return nil, errors.New("wrong host check")
	}
	return g.denial, nil
}

type leadWorktree struct {
	worktree.WorktreeOccPort
	branch               worktree.BranchInstanceSnapshot
	review               *worktree.BranchReviewRecord
	activeErr, verifyErr error
}

func (o leadWorktree) ActiveBranch(repo, branch string) (worktree.BranchInstanceSnapshot, error) {
	if repo != "/repo" || branch != "feat/topic" {
		return worktree.BranchInstanceSnapshot{}, errors.New("wrong active branch")
	}
	return o.branch, o.activeErr
}

func (o leadWorktree) VerifiedDelivery(repo string, branch worktree.BranchInstanceSnapshot, sha string) (*worktree.BranchReviewRecord, error) {
	if repo != "/repo" || branch.InstanceID != o.branch.InstanceID || sha != strings.Repeat("a", 40) {
		return nil, errors.New("unbound delivery")
	}
	return o.review, o.verifyErr
}

type scriptedLead struct {
	lead.LeadPort
	reply lead.LeadReply
	err   error
	bound func(func() error)
}

func (s scriptedLead) Dispatch(repo string, b snapshot.BranchInstanceSnapshot, tier string, conversation, action *string, onBound func() error) (lead.LeadReply, error) {
	if repo != "/raw" || b.InstanceID != "i1" || tier != "flash" {
		return lead.LeadReply{}, errors.New("unexpected lead binding")
	}
	if s.bound != nil {
		s.bound(onBound)
	} else if s.err == nil {
		if err := onBound(); err != nil {
			return lead.LeadReply{}, err
		}
	}
	return s.reply, s.err
}

func leadInput() grammar.Namespace {
	return grammar.Namespace{Command: "lead", Values: map[string]any{"repo": "/repo", "lead_repo": "/raw", "branch": "feat/topic", "tier": "flash"}}
}

func TestCLILeadContract(t *testing.T) {
	var f struct {
		Baseline string
		Cases    []struct {
			Report, Payload json.RawMessage
			Code            int
		}
	}
	raw, err := os.ReadFile("../../tests/fixtures/cli_lead.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatal(err)
	}
	if f.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(f.Cases) == 0 {
		t.Fatal("missing lead fixture")
	}
	for _, c := range f.Cases {
		b := snapshot.NewBranchInstanceSnapshot("refs/heads/feat/topic", "i1")
		r := &worktree.BranchReviewRecord{Round: 1, ContractVersion: 1, ReviewedSHA: vocab.CommitOID(strings.Repeat("a", 40)), MainBaseSHA: vocab.CommitOID(strings.Repeat("b", 40)), DiffStat: "diff", OutPath: "out", Verdict: "PASS", IntentAligned: true, BaseRef: vocab.MainRef}
		relay := scriptedLead{reply: lead.LeadReply{Conversation: "chat", Recipient: "recipient", ReportJSON: string(c.Report), Usage: []lead.UsageEntry{{Name: "input_tokens", Count: 3}, {Name: "input_tokens", Count: 7}}, DurationMS: 32}}
		rt := &container.RuntimeContainer{Guard: leadGuard{}, Relay: relay, OCC: leadWorktree{branch: b, review: r}}
		got, code, err := HandleLead(rt, leadInput())
		want, parseErr := jsonstrict.Decode(c.Payload)
		if err != nil || parseErr != nil || !reflect.DeepEqual(got, want) || code != c.Code {
			t.Fatalf("lead=%v,%d,%v want=%v,%d", got, code, err, want, c.Code)
		}
	}
}

func TestLeadDeliveryChecks(t *testing.T) {
	sha := strings.Repeat("a", 40)
	b := snapshot.NewBranchInstanceSnapshot("refs/heads/feat/topic", "i1")
	report := map[string]any{"branch": "feat/topic", "base_ref": vocab.MainRef, "verified_sha": sha, "reviewed_sha": sha, "review_verdict": "PASS", "intent_aligned": true, "base_sha": "base"}
	metadata := map[string]any{"tier": "flash"}
	for _, tc := range []struct {
		field     string
		value     any
		code      string
		hasReport bool
	}{
		{"error", "blocked", "LEAD_BLOCKED", true}, {"error", []any{1}, "LEAD_BLOCKED", true}, {"error", map[string]any{"code": 1}, "LEAD_BLOCKED", true},
		{"branch", "wrong", "LEAD_BRANCH_MISMATCH", false}, {"verified_sha", 1, "LEAD_NOT_VERIFIED", true}, {"reviewed_sha", "different", "LEAD_NOT_VERIFIED", true},
		{"review_verdict", "ISSUES_FOUND", "LEAD_NOT_VERIFIED", true}, {"intent_aligned", 1, "LEAD_NOT_VERIFIED", true}, {"base_ref", "else", "LEAD_BASE_MISMATCH", false},
		{"base_sha", "changed", "LEAD_BASE_MISMATCH", false},
	} {
		changed := maps.Clone(report)
		changed[tc.field] = tc.value
		rt := &container.RuntimeContainer{OCC: leadWorktree{branch: b, review: &worktree.BranchReviewRecord{BaseRef: vocab.MainRef, MainBaseSHA: "base"}}}
		_, err := checkedLead(rt, "/repo", b, metadata, changed)
		var failure *vocab.BbxError
		if !errors.As(err, &failure) || failure.Code != tc.code || (failure.Details["report"] != nil) != tc.hasReport {
			t.Errorf("field %s: %#v", tc.field, err)
		}
	}
	rt := &container.RuntimeContainer{OCC: leadWorktree{branch: b}}
	if _, err := checkedLead(rt, "/repo", b, metadata, report); err == nil {
		t.Fatal("missing review accepted")
	}
	domain := vocab.NewError("review", "DIRTY_CHILD_WORKTREE", "dirty")
	domain.Details = nil
	rt.OCC = leadWorktree{branch: b, verifyErr: domain}
	if _, err := checkedLead(rt, "/repo", b, metadata, report); !errors.Is(err, domain) || domain.Details["tier"] != "flash" {
		t.Fatalf("lost domain details: %v", err)
	}
	b.Contract.BaseRef = "refs/heads/feat/parent"
	rt.OCC = leadWorktree{branch: b}
	out, err := checkedLead(rt, "/repo", b, metadata, map[string]any{"branch": "feat/topic", "verified_sha": sha, "base_ref": b.Contract.BaseRef})
	if err != nil || out["review"] != nil || out["verified_sha"] != sha {
		t.Fatalf("child delivery: %v %v", out, err)
	}
}

func TestLeadFailures(t *testing.T) {
	b := snapshot.NewBranchInstanceSnapshot("refs/heads/feat/topic", "i1")
	reason := "host path denied"
	for _, rt := range []container.RuntimeContainer{
		{Guard: leadGuard{denial: &reason}},
		{Guard: leadGuard{}, RuntimeOptions: container.RuntimeOptions{ConfigDir: t.TempDir(), SnapshotRoot: filepath.Join(t.TempDir(), "releases", strings.Repeat("1", 40), "bbx-runtime")}},
		{Guard: leadGuard{}, OCC: leadWorktree{activeErr: errors.New("inactive")}},
		{Guard: leadGuard{}, OCC: leadWorktree{branch: b}, Relay: scriptedLead{reply: lead.LeadReply{ReportJSON: "{"}}},
		{Guard: leadGuard{}, OCC: leadWorktree{branch: b}, Relay: scriptedLead{reply: lead.LeadReply{ReportJSON: "[]"}}},
		{Guard: leadGuard{}, OCC: leadWorktree{branch: b}, Relay: scriptedLead{reply: lead.LeadReply{ReportJSON: "{}"}}},
	} {
		if _, code, err := HandleLead(&rt, leadInput()); err == nil || code == 0 {
			t.Fatalf("unexpected success %v", rt)
		}
	}
}

func TestLeadWriterHandoff(t *testing.T) {
	root := t.TempDir()
	oid := strings.Repeat("2", 40)
	runtime := filepath.Join(root, "releases", oid, "bbx-runtime")
	if err := os.MkdirAll(runtime, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(oid, filepath.Join(root, "releases", "current")); err != nil {
		t.Fatal(err)
	}
	config := t.TempDir()
	check := func(held bool) {
		t.Helper()
		lock, err := os.OpenFile(filepath.Join(config, defaults.OCCWritersLock), os.O_RDWR, 0)
		if err != nil {
			t.Fatal(err)
		}
		defer lock.Close()
		err = syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB)
		if (held && !errors.Is(err, syscall.EWOULDBLOCK)) || (!held && err != nil) {
			t.Fatalf("expected writer held=%v, got %v", held, err)
		}
	}
	b := snapshot.NewBranchInstanceSnapshot("refs/heads/feat/topic", "i1")
	rt := &container.RuntimeContainer{RuntimeOptions: container.RuntimeOptions{ConfigDir: config, SnapshotRoot: runtime}, Guard: leadGuard{}, OCC: leadWorktree{branch: b}}
	marker := errors.New("dispatch failed")
	for _, bound := range []func(func() error){nil, func(onBound func() error) {
		check(true)
		if err := onBound(); err != nil {
			t.Fatal(err)
		}
		check(false)
	}} {
		rt.Relay = scriptedLead{err: marker, bound: bound}
		if _, _, err := HandleLead(rt, leadInput()); !errors.Is(err, marker) {
			t.Fatalf("lost dispatch failure %v", err)
		}
		check(false)
	}
}
