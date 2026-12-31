package runtimehook

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"syscall"
	"testing"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/receipt"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/vocab"
)

type postLog struct {
	hookRecorder
	known     bool
	lookups   []string
	lookupErr error
}

func (l *postLog) HasPreflightEvent(key string) (bool, error) {
	l.lookups = append(l.lookups, key)
	return l.known, l.lookupErr
}

type postGuard struct {
	guard.SecurityGuardPort
	err error
}

func (g postGuard) ClassifyBBXCommand(command, cwd string) (*guard.ExtractedBbxCommand, error) {
	fields := strings.Fields(command)
	if len(fields) != 5 || fields[0] != "bbx" {
		return nil, g.err
	}
	return &guard.ExtractedBbxCommand{Subcommand: fields[1], RepoPath: fields[2], Positionals: fields[2:]}, g.err
}

func TestPostToolUseContract(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	for i, c := range hookCases(t, "hookpost") {
		log := &postLog{known: c["known"].(bool), lookups: []string{}, hookRecorder: hookRecorder{events: []ledger.FactEventInput{}}}
		err := HandlePostToolUse(c["raw"].(string), Runtime{Ledger: log, Guard: postGuard{}})
		if err != nil || !reflect.DeepEqual(wireValue(t, log.events), c["events"]) || !reflect.DeepEqual(wireValue(t, log.lookups), c["lookups"]) {
			t.Errorf("case %d %v events %v calls %v want %v", i, err, wireValue(t, log.events), log.lookups, c)
		}
	}
}

func TestPostLookupAndHostErrors(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	l := &postLog{lookupErr: errors.New("lookup failed")}
	data := `{"toolCall":{"name":"bbx_merge_main","args":{"branch":"test","repo":"project","verified_sha":"abababababababababababababababababababab"}}}`
	if err := HandlePostToolUse(data, Runtime{Ledger: l}); err != l.lookupErr {
		t.Fatalf("lookup error lost: %v", err)
	}
	if got := hostCommand(`{"toolCall":{"args":{"command":false,"command_line":"first","commandLine":"second"}}}`); got != "first" {
		t.Fatalf("host command %q", got)
	}
	if !truthy(map[string]any{"a": nil}) || truthy([]any{}) || !truthy([]any{0}) || truthy(map[string]any{}) {
		t.Fatal("host flags")
	}
	testErr := errors.New("classifier failed")
	if err := HandlePostToolUse(`{"toolCall":{"name":"run_command","args":{"command":"cmd"}}}`, Runtime{Guard: postGuard{err: testErr}}); err != testErr {
		t.Fatalf("classification failure %v", err)
	}
	l.lookupErr = nil
	l.err = vocab.NewError("ledger", "LEDGER_WRITE_FAILED", "")
	data = `{"conversationId":"A","toolCall":{"name":"bbx_merge_main","args":{"branch":"test","repo":"project","verified_sha":"abababababababababababababababababababab"}},"toolResult":"{\"ok\":true}"}`
	if err := HandlePostToolUse(data, Runtime{Ledger: l}); err != nil || len(l.events) != 2 {
		t.Fatalf("best effort marker interrupted post event: %v, %v", err, l.events)
	}
}

func writeStep(t *testing.T, path string, data []byte) {
	t.Helper()
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
}

func TestOverflowSessionAndBounds(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	dir := filepath.Join(container.AGYBrainDir(), "case-A")
	step := filepath.Join(dir, ".system_generated", "steps", "42")
	if err := os.MkdirAll(step, 0700); err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(step, "output.txt")
	check := func(output, session string, ok bool, exit int) {
		t.Helper()
		result, code, present := postResult(map[string]any{"toolResult": output}, dir, session)
		if !present || (result["ok"] == true) != ok || code != exit {
			t.Errorf("expected %v/%d got %v/%d", ok, exit, result, code)
		}
	}
	check(file, "case-A", false, 1)
	writeStep(t, file, []byte(`{"ok":true}`))
	check("Full output saved to "+file+".", "case-A", true, 0)
	check(file+" "+file, "case-A", false, 1)
	check("("+file+")", "case-A", true, 0)
	check(file+".bak", "case-A", false, 1)
	check(file, "other", false, 1)
	check("Command exited with code 2.\nCommand output:\n"+file, "case-A", true, 2)
	check(step+"/../42/output.txt", "case-A", false, 1)
	writeStep(t, file, []byte("Command exited with code 3.\nCommand output:\n{\"ok\":true}"))
	check(file, "case-A", true, 3)
	alias := filepath.Join(filepath.Dir(step), "43")
	if err := os.Symlink("42", alias); err != nil {
		t.Fatal(err)
	}
	check(filepath.Join(alias, "output.txt"), "case-A", false, 1)
	writeStep(t, file, []byte{0xff})
	check(file, "case-A", false, 1)
	writeStep(t, file, make([]byte, receipt.MCPOutputLimitBytes+1))
	check(file, "case-A", false, 1)
	if err := os.Remove(file); err != nil {
		t.Fatal(err)
	}
	if err := syscall.Mkfifo(file, 0600); err != nil {
		t.Fatal(err)
	}
	check(file, "case-A", false, 1)
}

func TestHostResultPrecedence(t *testing.T) {
	content := map[string]any{"content": []any{map[string]any{"type": "text", "text": "{\"ok\":true}"}}, "isError": true}
	data, err := json.Marshal(map[string]any{"toolCall": map[string]any{"name": "bbx_exec"}, "toolResult": content})
	if err != nil {
		t.Fatal(err)
	}
	l := &postLog{}
	if err := HandlePostToolUse(string(data), Runtime{Ledger: l}); err != nil || len(l.events) != 1 || l.events[0].ExitCode != 1 {
		t.Fatalf("host error lost %v %v", l.events, err)
	}
}

func TestStepFileIdentity(t *testing.T) {
	dir := t.TempDir()
	link := filepath.Join(t.TempDir(), "session")
	if err := os.Symlink(dir, link); err != nil {
		t.Fatal(err)
	}
	for _, invalid := range []string{link, dir, filepath.Join(dir, "missing")} {
		if got, _ := readStep(invalid, "42"); got != nil {
			t.Fatal("unexpected step outside pinned session")
		}
	}
	step := filepath.Join(dir, ".system_generated", "steps", "42")
	if err := os.MkdirAll(step, 0700); err != nil {
		t.Fatal(err)
	}
	writeStep(t, filepath.Join(step, "secret"), []byte(`{"ok":true}`))
	if err := os.Symlink("secret", filepath.Join(step, "output.txt")); err != nil {
		t.Fatal(err)
	}
	if got, _ := readStep(dir, "42"); got != nil {
		t.Fatal("accepted symlink step output")
	}
}
