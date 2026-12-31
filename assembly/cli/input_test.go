package cli

import (
	"encoding/json"
	"errors"
	"io"
	"os"
	"slices"
	"strings"
	"testing"
	"testing/iotest"

	"bbx-go/assembly/container"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

type inputGuard struct {
	guard.SecurityGuardPort
	commands   []string
	reason     *string
	err        error
	phase, dir string
}

func (g *inputGuard) ValidateVerifyCommand(command, cwd string) (*string, error) {
	g.commands = append(g.commands, command)
	g.dir = cwd
	return g.reason, g.err
}

func (g *inputGuard) ValidateBBXPaths(phase string, args map[string]any, cwd string, child *string, archive bool) (*string, error) {
	g.phase, g.dir = phase, cwd
	return g.reason, g.err
}

func inputFailure(t *testing.T, err error, phase, code string) {
	t.Helper()
	var failure *vocab.BbxError
	if !errors.As(err, &failure) || failure.Code != code || failure.Phase != phase || failure.ExitCode != 2 {
		t.Fatalf("expected %s/%s, got %v", phase, code, err)
	}
}

func TestCLIInputContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/cliinput.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Phase    string
			Values   map[string]any
			Commands []string
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatal("input fixture", err)
	}
	for _, tc := range fixture.Cases {
		g := &inputGuard{}
		rt := &container.RuntimeContainer{Guard: g}
		if err := CheckVerifiers(rt, tc.Phase, "/repo", tc.Values); err != nil || !slices.Equal(g.commands, tc.Commands) || len(g.commands) > 0 && g.dir != "/repo" {
			t.Fatalf("%s %v %v", tc.Phase, g.commands, err)
		}
		if err := CheckHostPaths(rt, tc.Phase, tc.Values); err != nil || g.phase != tc.Phase || g.dir != runtimeenv.ResolvePath(".") {
			t.Fatal(g, err)
		}
	}
}

func TestInputGuardRejection(t *testing.T) {
	reason := "blocked"
	g := &inputGuard{reason: &reason}
	rt := &container.RuntimeContainer{Guard: g}
	input := map[string]any{"gate": "go test"}
	inputFailure(t, CheckHostPaths(rt, "branch", input), "branch", "HOST_PATH_DISALLOWED")
	inputFailure(t, CheckVerifiers(rt, "branch", "/repo", input), "branch", "VERIFY_CMD_DISALLOWED")
	g.err = io.ErrUnexpectedEOF
	if !errors.Is(CheckHostPaths(rt, "branch", input), g.err) || !errors.Is(CheckVerifiers(rt, "branch", "/repo", input), g.err) {
		t.Fatal("port error lost")
	}
}

func TestReadCLIJSON(t *testing.T) {
	root := runtimeenv.ResolvePath(t.TempDir())
	t.Setenv("HOME", root)
	path := root + "/source.json"
	_, err := ReadJSONFile(path, "exec")
	inputFailure(t, err, "exec", "INVALID_JSON_FILE")
	if _, err := SourceFile(path, "--plan", "review"); err == nil {
		t.Fatal("missing file accepted")
	}
	if source, err := SourceFile(nil, "--plan", "review"); source != "" || err != nil {
		t.Fatal(source, err)
	}
	if err := os.WriteFile(path, []byte{0xff}, 0600); err != nil {
		t.Fatal(err)
	}
	_, err = ReadJSONFile(path, "exec")
	inputFailure(t, err, "exec", "INVALID_JSON_FILE")
	if err := os.WriteFile(path, []byte("{\"key\":4}"), 0600); err != nil {
		t.Fatal(err)
	}
	if source, err := SourceFile("~/source.json", "--plan", "review"); err != nil || source != path {
		t.Fatal(source, err)
	}
	if v, err := ReadJSONFile("~/source.json", "exec"); err != nil || v.(map[string]any)["key"] != 4 {
		t.Fatal(v, err)
	}
	if v, err := ReadStdinJSON(strings.NewReader("[1]"), "submit"); err != nil || v.([]any)[0] != 1 {
		t.Fatal(v, err)
	}
	_, err = ReadStdinJSON(iotest.ErrReader(io.ErrUnexpectedEOF), "submit")
	inputFailure(t, err, "submit", "INVALID_JSON")
	_, err = ReadStdinJSON(strings.NewReader("{\"x\":1,\"x\":2}"), "submit")
	if err == nil {
		t.Fatal("duplicate key accepted")
	}
}

func TestPlanSessionOwnership(t *testing.T) {
	root := runtimeenv.ResolvePath(t.TempDir())
	t.Setenv("HOME", root)
	brain := container.AGYBrainDir()
	for _, id := range []string{"Plan_1", "Plan_2"} {
		if err := os.MkdirAll(brain+"/"+id, 0700); err != nil {
			t.Fatal(err)
		}
	}
	if v, err := ResolveAGYSession(nil); v != nil || err != nil {
		t.Fatal(v, err)
	}
	session, other, missing := "Plan_1", "Plan_2", "absent"
	dir := brain + "/" + session
	plan := dir + "/plan.md"
	alias := root + "/outside.md"
	unresolved := brain + "/absent/plan.md"
	for _, name := range []*string{nil, &alias, &dir, &plan} {
		got, err := SessionFromPlan(name, &session)
		if err != nil || got == nil || *got != dir {
			t.Fatal(got, err)
		}
	}
	if got, err := SessionFromPlan(&plan, nil); err != nil || got == nil || *got != dir {
		t.Fatal(got, err)
	}
	_, err := SessionFromPlan(&plan, &missing)
	inputFailure(t, err, "cli", "AGY_SESSION_NOT_FOUND")
	_, err = SessionFromPlan(&unresolved, nil)
	inputFailure(t, err, "cli", "AGY_SESSION_NOT_FOUND")
	_, err = SessionFromPlan(&plan, &other)
	inputFailure(t, err, "cli", "AGY_SESSION_MISMATCH")
	input := "existing"
	guidance := "Primary-source plan artifacts and scratch/ reports explicitly referenced under " + dir + " are strictly read-only; never modify them or read .system_generated/logs/."
	if PrependAGYSessionGuidance(&input, nil) != &input || *PrependAGYSessionGuidance(nil, &dir) != guidance || *PrependAGYSessionGuidance(&input, &dir) != guidance+"\nexisting" {
		t.Fatal("session boundary lost")
	}
}

func TestExplicitEmptyCLIOptions(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	_, err := SourceFile("", "--plan", "review")
	inputFailure(t, err, "review", "SOURCE_FILE_NOT_FOUND")
	_, err = SourceFile(1, "--plan", "review")
	inputFailure(t, err, "review", "INVALID_SOURCE_FILE")
	for _, raw := range []any{"", 1} {
		_, err = ResolveAGYSession(raw)
		inputFailure(t, err, "cli", "AGY_SESSION_NOT_FOUND")
	}
}
