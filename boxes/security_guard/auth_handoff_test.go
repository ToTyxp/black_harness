package securityguard_test

import (
	"os"
	"path/filepath"
	"slices"
	"testing"

	security "bbx-go/boxes/security_guard"
	"bbx-go/contracts/ports/guard"
)

func TestGuardAuthHandoff(t *testing.T) {
	req := guard.NewHostToolRequest("read_file")
	req.TranscriptPath = filepath.Join(t.TempDir(), "events.jsonl")
	req.LastUserInput = "Inspect project"
	check := func(content string, want guard.AuthKind) *guard.SubagentLock {
		t.Helper()
		if err := os.WriteFile(req.TranscriptPath, []byte(content), 0600); err != nil {
			t.Fatal(err)
		}
		auth := security.Authenticate(req)
		if auth.Kind != want {
			t.Fatalf("got %+v, want %q", auth, want)
		}
		return auth.Lock
	}
	const user = `{"type":"USER_INPUT","content":"Read"}` + "\n"
	const parent = `{"type":"SYSTEM_MESSAGE","content":"<SYSTEM_MESSAGE>[Message] sender=lead content=Read docs</SYSTEM_MESSAGE>"}` + "\n"
	check(user, guard.AuthCoordinator)
	req.Subagent = true
	check(user, guard.AuthSubagent)
	req.Subagent = false
	check(user+parent, guard.AuthSubagent)
	check(user+"{", guard.AuthUntrusted)
	req.LastUserInput = "[SUBAGENT_LOCK role=squad_lead branch=refs/heads/feat/job repo=/example protect=Docs/**,docs/**]"
	lock := check(user, guard.AuthLocked)
	if lock == nil || lock.Role != guard.RoleSquadLead || lock.Branch != "feat/job" || !slices.Equal(lock.Protect, []string{"docs/**"}) {
		t.Fatalf("invalid lock handoff: %+v", lock)
	}
	check(user+parent, guard.AuthSubagent)
	check("{}", guard.AuthUntrusted)
}
