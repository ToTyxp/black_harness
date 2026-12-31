package agyrelay

import (
	"errors"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/lead"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func branchSetup(t *testing.T) (*AgyRelay, string, snapshot.BranchInstanceSnapshot, string) {
	t.Helper()
	repo := runtimeenv.ResolveCanonicalPath(t.TempDir())
	mkdir(t, filepath.Join(repo, ".git"))
	t.Setenv("PATH", t.TempDir())
	relay := New(repo)
	mkdir(t, relay.directory)
	b := snapshot.BranchInstanceSnapshot{Coordinator: "codex", InstanceID: "instance", TargetRef: "refs/heads/feat/a", ContractVersion: 2, Contract: snapshot.BranchContract{Gate: "check"}}
	path := filepath.Join(relay.directory, runtimeenv.LeadBindingKey(repo, b.InstanceID))
	return relay, repo, b, path
}

func TestAgyRelayContract(t *testing.T) {
	r, repo, b, _ := branchSetup(t)
	b.Contract.Protect = []string{"a/\"b", "c"}
	want := `[SUBAGENT_LOCK role=squad_lead branch=feat/a repo="` + repo + `" protect='a/"b,c']`
	if got, err := branchLock(repo, b); err != nil || got != want {
		t.Fatalf("%q, %v", got, err)
	}
	_, err := branchLock("x\"'", b)
	domainCode(t, err, "INVALID_LOCK_FIELD")
	for _, bad := range []string{"a,b", "a\nb", "a\rb", "a\x00b"} {
		b.Contract.Protect = []string{bad}
		_, err := r.Dispatch(repo, b, "flash", nil, nil, nil)
		domainCode(t, err, "INVALID_LOCK_FIELD")
	}
	b.Contract.Gate = " \t"
	_, err = r.Dispatch(repo, b, "flash", nil, nil, nil)
	domainCode(t, err, "CODEX_BRANCH_REQUIRED")
	b.Coordinator = "other"
	b.Contract.Gate = "check"
	_, err = r.Dispatch(repo, b, "flash", nil, nil, nil)
	domainCode(t, err, "CODEX_BRANCH_REQUIRED")
}

func TestBindingIntegrity(t *testing.T) {
	r, repo, b, path := branchSetup(t)
	dispatch := func() error { _, err := r.Dispatch(repo, b, "flash", nil, nil, nil); return err }
	domainCode(t, dispatch(), "AGY_UNAVAILABLE")
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatal("unavailable process created binding")
	}
	for _, body := range []string{`{"x":1,"x":2}`, `{"x":NaN}`, `{"x":1e999}`, `{"contract_version":2}`, "[]"} {
		writeFile(t, path, body)
		domainCode(t, dispatch(), "AGY_PROTOCOL_ERROR")
		if data, err := os.ReadFile(path); err != nil || string(data) != body {
			t.Fatal("invalid binding changed")
		}
	}
	f, err := atomicio.FileLock(path+".lock", false)
	if err != nil {
		t.Fatal(err)
	}
	domainCode(t, dispatch(), "LEAD_BUSY")
	f.Close()
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(path+".lock", path); err != nil {
		t.Fatal(err)
	}
	domainCode(t, dispatch(), "AGY_PROTOCOL_ERROR")
	if err := os.Remove(path + ".lock"); err != nil {
		t.Fatal(err)
	}
	mkdir(t, path+".lock")
	domainCode(t, dispatch(), "AGY_PROTOCOL_ERROR")
}

func TestPersistBeforeContactNotification(t *testing.T) {
	r, repo, b, path := branchSetup(t)
	writeFile(t, path, `{"contract_version":1}`)
	req := request{tier: "flash", action: "start"}
	start := func(_ string, events *stream) (lead.LeadReply, error) {
		return lead.LeadReply{}, events.bind(session, recipient)
	}
	calls := 0
	onBound := func() error {
		calls++
		obj, err := readBinding(path)
		if err != nil || obj["recipient"] != recipient || obj["primary_key"] != filepath.Base(path) || obj["contract_version"] != 2 {
			t.Fatalf("binding before callback: %v, %v", obj, err)
		}
		_, err = r.Dispatch(repo, b, "flash", nil, nil, nil)
		domainCode(t, err, "LEAD_BUSY")
		return os.ErrNotExist
	}
	_, err := r.dispatch(repo, b, req, "", onBound, start)
	failure := domainCode(t, err, "AGY_PROTOCOL_ERROR")
	if len(failure.Details) != 4 || failure.Details["conversation"] != session || calls != 1 {
		t.Fatalf("lost binding %#v calls %d", failure, calls)
	}
	_, err = r.Dispatch(repo, b, "flash", nil, nil, nil)
	domainCode(t, err, "LEAD_ALREADY_BOUND")
	id, action := session, "sync"
	_, err = r.Dispatch(repo, b, "inherit", &id, &action, nil)
	domainCode(t, err, "RELAY_SESSION_MISMATCH")
	_, err = r.Dispatch(repo, b, "flash", &id, nil, nil)
	domainCode(t, err, "AGY_PROTOCOL_ERROR")
	_, err = r.Dispatch(repo, b, "flash", &id, &action, nil)
	domainCode(t, err, "AGY_UNAVAILABLE")
	req.action = action
	_, err = r.dispatch(repo, b, req, id, nil, func(_ string, s *stream) (lead.LeadReply, error) {
		if s.request.message != lead.RelayResume()["sync"] || s.request.recipient != recipient || s.expected != id {
			t.Fatalf("resume %+v", s.request)
		}
		return start(repo, s)
	})
	if err != nil {
		t.Fatal(err)
	}
}

func TestRelayLocalFailures(t *testing.T) {
	r, repo, b, path := branchSetup(t)
	writeFile(t, path, "{}")
	_, err := New(path).Dispatch(repo, b, "flash", nil, nil, nil)
	domainCode(t, err, "AGY_PROTOCOL_ERROR")
	_, err = r.dispatch(repo, b, request{}, "", nil, func(_ string, s *stream) (lead.LeadReply, error) {
		if err := os.Remove(path); err != nil {
			t.Fatal(err)
		}
		mkdir(t, path)
		return lead.LeadReply{}, s.bind(session, recipient)
	})
	domainCode(t, err, "AGY_PROTOCOL_ERROR")
	original := &vocab.BbxError{Code: "user"}
	if got := failure(original, map[string]any{"k": "v"}); !errors.Is(got, original) || original.Details["k"] != "v" {
		t.Fatalf("callback: %v", got)
	}
	other := t.TempDir()
	writeFile(t, filepath.Join(other, ".git"), "not-a-gitfile")
	_, err = r.Dispatch(other, b, "flash", nil, nil, nil)
	domainCode(t, err, "AGY_PROTOCOL_ERROR")
}
