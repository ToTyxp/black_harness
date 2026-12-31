package securityguard

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"testing"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/runtimeenv"
)

func TestGuardOutputContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_output.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Lock, Child string
		Cases       []struct {
			Out, Action, Reason string
			Review, Detached    bool
		}
	}
	if err = json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	lock := Authenticate(guard.HostToolRequest{LastUserInput: f.Lock}).Lock
	paths := ProtectedPaths{Home: "/example/home", ProtectSliceWorktrees: true}
	for _, tc := range f.Cases {
		got, err := execOutDenial(tc.Out, *lock, guard.NewBranchWorktreeStatus(f.Child, !tc.Detached), guard.HostToolRequest{}, "/example", paths, !tc.Review)
		if err != nil || got != tc.Reason || (got == "") != (tc.Action == "allow") {
			t.Errorf("%q: got %q %v want %+v", tc.Out, got, err, tc)
		}
	}
}

func TestGuardOutputHandoff(t *testing.T) {
	home := t.TempDir()
	alias := filepath.Join(t.TempDir(), "alias")
	if err := os.Symlink(home, alias); err != nil {
		t.Fatal(err)
	}
	brain := runtimeenv.ExpandHostUser(WorkerReadonlyRoots()[0], home)
	session := filepath.Join(brain, "session")
	if err := os.MkdirAll(session, 0700); err != nil {
		t.Fatal(err)
	}
	transcript := filepath.Join(session, "events.jsonl")
	if err := os.WriteFile(transcript, []byte("{}\n"), 0600); err != nil {
		t.Fatal(err)
	}
	req := guard.HostToolRequest{TranscriptPath: transcript, ConversationID: "session"}
	scratch := filepath.Join(session, "scratch")
	if roots := sessionScratch(req, alias, true); len(roots) != 2 || !slices.Contains(roots, scratch) {
		t.Fatal(roots)
	}
	req.ConversationID = ""
	if len(sessionScratch(req, alias, true)) != 0 || len(sessionScratch(req, alias, false)) != 2 {
		t.Fatal("required session binding not enforced")
	}
	req.ConversationID = "different"
	if len(sessionScratch(req, home, true)) != 0 {
		t.Fatal("accepted a different session")
	}
	req.ConversationID = "session"
	req.TranscriptPath = filepath.Join(scratch, "events")
	if len(sessionScratch(req, home, true)) != 0 {
		t.Fatal("accepted a transcript in scratch")
	}
	if err := os.Symlink(transcript, filepath.Join(session, "alias")); err != nil {
		t.Fatal(err)
	}
	req.TranscriptPath = filepath.Join(session, "alias")
	if len(sessionScratch(req, home, true)) != 0 {
		t.Fatal("accepted a linked transcript")
	}
	req.TranscriptPath = transcript
	if err := os.Symlink("elsewhere", scratch); err != nil {
		t.Fatal(err)
	}
	if len(sessionScratch(req, home, true)) != 0 {
		t.Fatal("accepted linked scratch")
	}
}

func TestGuardOutputRejections(t *testing.T) {
	req := guard.HostToolRequest{}
	status := guard.NewBranchWorktreeStatus("/child", true)
	deputy := guard.SubagentLock{Repo: "/repo", Role: guard.RoleDeputy}
	paths := ProtectedPaths{Home: "/home"}
	for _, out := range []string{" ", "/other", "/tmp/probe", "/child/src/file"} {
		if reason, err := execOutDenial(out, deputy, status, req, "/repo", paths, true); err != nil || reason == "" {
			t.Fatal(reason, err)
		}
	}
	status.AllowedScope = []string{"../other"}
	for _, out := range []string{"\x00", "/child/src/file"} {
		if _, err := execOutDenial(out, deputy, status, req, "/repo", paths, true); err == nil {
			t.Fatal(out)
		}
	}
}
