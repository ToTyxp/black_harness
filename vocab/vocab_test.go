package vocab_test

import (
	"math"
	"strings"
	"testing"

	"bbx-go/vocab"
)

func expectCode(t *testing.T, err error, code string) {
	t.Helper()
	failure, ok := err.(*vocab.BbxError)
	if !ok || failure.Code != code || failure.Phase != "plan" || failure.ExitCode != 1 || failure.Error() == "" {
		t.Fatalf("want %s in plan, got %#v", code, err)
	}
}

func TestVocabContract(t *testing.T) {
	err := vocab.NewError("", "", "")
	if err.Code != "INTERNAL_ERROR" || err.Phase != "bbx" || err.Error() != err.Code || err.ExitCode != 1 {
		t.Fatalf("defaults: %#v", err)
	}
	err = vocab.NewError("submit", "BAD_BRANCH", "Bad target")
	err.ExitCode = vocab.TempFailureExitCode
	for _, key := range []string{"ok", "phase", "code", "error", "id"} {
		err.Details[key] = "x"
	}
	payload := err.Payload()
	if len(payload) != 5 || payload["ok"] != false || payload["phase"] != "submit" || payload["error"] != err.Error() || payload["code"] != err.Code || payload["id"] != "x" {
		t.Fatalf("details clobbered the envelope: %v", payload)
	}
	payload["id"] = "other"
	if err.Payload()["id"] != "x" || err.ExitCode != 75 {
		t.Fatalf("payload aliases details or exit code changed: %#v", err)
	}
}

func TestIdentifiers(t *testing.T) {
	bound := strings.Repeat("a", 64)
	for _, raw := range []any{bound, vocab.RunID("run"), vocab.SliceID("slice"), vocab.EventID("event")} {
		if id, err := vocab.ParseRunID(raw, "plan"); err != nil || id == "" {
			t.Errorf("run %v: %v, %v", raw, id, err)
		}
	}
	for _, raw := range []any{nil, true, false, 3, "", ".x", "-x", "a..b", "a.lock", "a/", "a\n", bound + "z", "CHILDREN"} {
		id, err := vocab.ParseRunID(raw, "plan")
		expectCode(t, err, "BAD_RUN_ID")
		if id != "" {
			t.Errorf("invalid value leaked: %q", id)
		}
	}
	if slice, err := vocab.ParseSliceID("children", "plan"); slice != "children" || err != nil {
		t.Fatalf("child directory only reserved for runs: %q, %v", slice, err)
	}
	for _, raw := range []any{bound + "x", "a..b", "file.lock", 1} {
		_, err := vocab.ParseSliceID(raw, "plan")
		expectCode(t, err, "BAD_SLICE_ID")
	}
	for _, length := range []int{40, 64} {
		raw := strings.Repeat("A1", length/2)
		if oid, err := vocab.ParseCommitOID(vocab.CommitOID(raw), "plan"); err != nil || string(oid) != strings.ToLower(raw) {
			t.Fatalf("OID %q: %q, %v", raw, oid, err)
		}
	}
	for _, raw := range []any{nil, strings.Repeat("x", 40), strings.Repeat("a", 41), "abc"} {
		_, err := vocab.ParseCommitOID(raw, "plan")
		expectCode(t, err, "BAD_COMMIT_OID")
	}
}

func TestDiagnostics(t *testing.T) {
	if got := vocab.QuoteDiagnostic("\a\v\f"); got != `'\x07\x0b\x0c'` {
		t.Errorf("control characters quoted as %q", got)
	}
	for _, tc := range []struct {
		raw  any
		want string
	}{
		{nil, "None"}, {true, "True"}, {1, "1"}, {1.0, "1.0"},
		{math.Inf(1), "inf"}, {math.Inf(-1), "-inf"}, {math.NaN(), "nan"},
		{1e15, "1000000000000000.0"}, {1e16, "1e+16"}, {1e-5, "1e-05"}, {1e-4, "0.0001"},
		{[]any{"a'b", false}, "[\"a'b\", False]"},
		{map[string]any{"k": "v"}, "{'k': 'v'}"},
		{"a'\"\\\t\r\n\x01\u2028\U000E0001", `'a\'"\\\t\r\n\x01\u2028\U000e0001'`},
	} {
		_, err := vocab.ParseRunID(tc.raw, "plan")
		expectCode(t, err, "BAD_RUN_ID")
		if got := err.Error(); got != "Invalid run_id: "+tc.want {
			t.Errorf("got %q, want %q", got, tc.want)
		}
	}
}

func TestBranches(t *testing.T) {
	bound := strings.Repeat("a", 80)
	for _, name := range []string{"topic", "a/b", "HEADx", "a./b", "head", bound} {
		branch, err := vocab.ParseOrdinaryBranchRef(name, "plan")
		if err != nil || string(branch) != vocab.HeadsPrefix+name || vocab.ShortBranchName(branch) != name {
			t.Fatalf("short branch %q: %q, %v", name, branch, err)
		}
		if full, err := vocab.ParseBranchRef(branch, true, "plan"); err != nil || full != branch {
			t.Errorf("qualified branch %q: %q, %v", branch, full, err)
		}
	}
	if ref, err := vocab.ParseBranchRef("main", false, "plan"); ref != vocab.MainRef || err != nil {
		t.Fatalf("explicitly allowed main: %q, %v", ref, err)
	}
	for _, name := range []string{"main", "refs/heads/mAiN"} {
		_, err := vocab.ParseOrdinaryBranchRef(name, "plan")
		expectCode(t, err, "MAIN_BRANCH_DENY")
	}
	for _, name := range []any{nil, "", " ", "HEAD", "-bad", "/abs", "refs/bad", "x/", "a..b", "a.", "a.lock/b", "a//b", bound + "z", "refs/heads/", "refs/heads/refs/heads/nested"} {
		_, err := vocab.ParseBranchRef(name, false, "plan")
		expectCode(t, err, "BAD_BRANCH")
	}
	const reserved = "topic--DEP-child"
	ref, err := vocab.ParseBranchRef(reserved, true, "plan")
	if err != nil || vocab.IsOrdinaryBranch(ref) || vocab.IsOrdinaryBranch(reserved) {
		t.Fatalf("delegation syntax: %q, %v", ref, err)
	}
	_, err = vocab.ParseOrdinaryBranchRef(reserved, "plan")
	expectCode(t, err, "BAD_BRANCH")
}

func TestProtocol(t *testing.T) {
	if vocab.TurnTimeoutExitCode != 124 || vocab.TempFailureExitCode != 75 || vocab.ColdArchiveRetentionSec != 1209600 {
		t.Fatal("process or retention protocol changed")
	}
	for actual, want := range map[string]string{
		vocab.WorktreeRootPrefix: ".bbx-worktrees-", vocab.ChildWorktreesDir: "children",
		vocab.DelegationBranchSep: "--dep-", vocab.HeadsPrefix: "refs/heads/", vocab.MainRef: "refs/heads/main",
		vocab.ApprovalPolicyFilename: "approval_policy.json", vocab.WorkspaceIDFile: "workspace_id",
		vocab.WorkspaceBindingFile: ".bbx-workspace.json", vocab.WorkerCWDDir: ".worker-cwd",
		vocab.ArchiveSubdir: "archive", vocab.RunNamesSubdir: "run-names", vocab.PolicyLockFile: ".policy.lock",
		vocab.LocksSubdir: "locks", vocab.RunLocksSubdir: "runs", vocab.SliceLocksSubdir: "slices",
		vocab.JJLocksSubdir: "jj-locks", vocab.GateSlotsSubdir: "gate-slots", vocab.LeasesSubdir: "leases",
		vocab.JJSubdir: "jj", vocab.JobsSubdir: "jobs", vocab.RequestsSubdir: "requests",
		vocab.MergesSubdir: "merges", vocab.InstancesSubdir: "instances", vocab.DelegationBranchesSubdir: "delegation_branches",
		vocab.DelegationsSubdir: "delegations",
	} {
		if actual != want {
			t.Errorf("got %q, want %q", actual, want)
		}
	}
	if vocab.DelegationWorktreesDir != "delegations" {
		t.Errorf("delegation worktrees: %q", vocab.DelegationWorktreesDir)
	}
}
