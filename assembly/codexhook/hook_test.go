package codexhook

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"bbx-go/assembly/codexproject"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

type fakeGuard struct {
	guard.SecurityGuardPort
	request *guard.HostToolRequest
	action  guard.VerdictAction
	err     error
}

func (g *fakeGuard) InspectCodexTool(req guard.HostToolRequest, child bool, b guard.BranchBindingLookup) (guard.GuardVerdict, error) {
	if req.Subagent != child {
		return guard.GuardVerdict{}, errors.New("inconsistent child flag")
	}
	g.request = &req
	return guard.GuardVerdict{Action: g.action, Rule: "policy", Reason: "确认操作"}, g.err
}

type fakeLog struct {
	ledger.FactLedgerPort
	event *ledger.FactEventInput
}

func (l *fakeLog) AppendEvent(e ledger.FactEventInput) (vocab.EventID, error) {
	l.event = &e
	return "sample", nil
}

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func testProject(t *testing.T) (string, string, string) {
	t.Helper()
	root := runtimeenv.ResolveCanonicalPath(t.TempDir())
	t.Setenv("HOME", root)
	t.Setenv("CODEX_HOME", filepath.Join(root, ".codex"))
	repo := filepath.Join(root, "repo")
	snap := filepath.Join(root, "release")
	current := filepath.Join(root, "current")
	must(t, os.Symlink("release", current))
	entry := filepath.Join(snap, codexproject.Entry)
	prompt := filepath.Join(snap, codexproject.Prompt)
	for _, dir := range []string{filepath.Dir(entry), filepath.Dir(prompt), filepath.Join(repo, ".git"), filepath.Join(repo, ".codex"), filepath.Join(repo, "nested")} {
		must(t, os.MkdirAll(dir, 0700))
	}
	must(t, os.WriteFile(entry, nil, 0444))
	must(t, os.WriteFile(prompt, []byte("协调规则\n"), 0444))
	must(t, os.WriteFile(filepath.Join(repo, "nested", ".git"), []byte("gitdir: linked"), 0600))
	groups := codexproject.ProjectHooks(repo, current)
	hooks := object{}
	for event, group := range groups {
		hooks[event] = []any{group}
	}
	cfg, err := jsonstrict.Marshal(object{"hooks": hooks})
	must(t, err)
	must(t, os.WriteFile(filepath.Join(repo, codexproject.Hooks), cfg, 0600))
	return root, repo, entry
}

func value(t *testing.T, input any) any {
	t.Helper()
	data, err := json.Marshal(input)
	must(t, err)
	result, err := jsonstrict.Decode(data)
	must(t, err)
	return result
}

func TestCodexHookContract(t *testing.T) {
	root, repo, entry := testProject(t)
	data, err := os.ReadFile("../../tests/fixtures/codexhook.json")
	must(t, err)
	decoded, err := jsonstrict.Decode(bytes.ReplaceAll(data, []byte("$ROOT"), []byte(root)))
	must(t, err)
	cases := decoded.(object)["cases"].([]any)
	if len(cases) == 0 {
		t.Fatal("no hook cases")
	}
	for i, raw := range cases {
		c := raw.(object)
		log := &fakeLog{}
		g := &fakeGuard{action: guard.VerdictAction(c["verdict"].(string))}
		prompt := ""
		build := func() (Runtime, error) {
			return Runtime{ConfigDir: filepath.Join(root, "cfg"), Guard: g, Ledger: log,
				Dialog: func(ctx context.Context, message string, timeout int) (string, error) {
					prompt = message
					return c["decision"].(string), nil
				}}, nil
		}
		request, err := jsonstrict.Marshal(c["payload"])
		must(t, err)
		var out bytes.Buffer
		must(t, Run([]string{"--repo", repo, "--event", c["event"].(string)}, bytes.NewReader(request), &out, entry, build))
		actual, err := jsonstrict.Decode(out.Bytes())
		must(t, err)
		if !reflect.DeepEqual(actual, c["expect"]) || !reflect.DeepEqual(value(t, g.request), c["req"]) || !reflect.DeepEqual(value(t, log.event), c["audit"]) || prompt != c["prompt"] {
			t.Errorf("case %d response %v req %v audit %v prompt %s want %v", i, actual, g.request, log.event, prompt, c)
		}
		for _, b := range out.Bytes() {
			if b > 127 {
				t.Fatalf("case %d expected ASCII", i)
			}
		}
	}
}

func TestCodexHookFailures(t *testing.T) {
	root, repo, entry := testProject(t)
	bad := errors.New("bad setup")
	failBuild := func() (Runtime, error) { return Runtime{}, bad }
	event := codexproject.PreToolUse
	p := object{"cwd": repo, "hook_event_name": event, "session_id": "session", "tool_name": "Bash", "tool_input": object{}}
	for _, build := range []func() (Runtime, error){
		failBuild,
		func() (Runtime, error) { return Runtime{Guard: &fakeGuard{err: bad}}, nil },
		func() (Runtime, error) { return Runtime{Guard: &fakeGuard{action: "ask"}, Ledger: &fakeLog{}}, nil },
	} {
		if got := handle(event, repo, entry, p, build); !reflect.DeepEqual(got, fail(event)) {
			t.Errorf("not denied %v", got)
		}
	}
	if physical(filepath.Join(root, "missing")) != "" {
		t.Fatal("missing path resolved")
	}
	if got := sessionStart(root, "startup", false); !reflect.DeepEqual(got, fail(codexproject.SessionStart)) {
		t.Fatal("missing prompt")
	}
	if hasMarker([]any{}) || hasMarker(object{}) || !hasMarker(object{"a": 1}) {
		t.Fatal("invalid marker")
	}
	t.Setenv("CODEX_HOME", filepath.Join(root, "cfg", "child"))
	if !childSession(p, filepath.Join(root, "cfg")) {
		t.Fatal("config child not recognized")
	}
	must(t, os.Remove(filepath.Join(repo, codexproject.Hooks)))
	got := handle(event, repo, entry, p, func() (Runtime, error) { t.Fatal("built stale runtime"); return Runtime{}, nil })
	if !reflect.DeepEqual(got, fail(event)) {
		t.Fatal("stale registration")
	}
	for _, args := range [][]string{{"--bad"}, {"--event"}, {"--event", "Other"}, {"--event=PreToolUse"}, {"--repo=" + repo, "--event=PreToolUse"}} {
		var out bytes.Buffer
		must(t, Run(args, strings.NewReader("bad"), &out, entry, nil))
		if !strings.Contains(out.String(), "permissionDecisionReason") {
			t.Fatalf("malformed input %v produced %s", args, out.String())
		}
	}
}

func TestEmptyProjectArgumentPreservesSessionEvent(t *testing.T) {
	var out bytes.Buffer
	raw := strings.NewReader(`{"hook_event_name":"SessionStart","session_id":"A","cwd":"/tmp"}`)
	must(t, Run([]string{"--repo", "", "--event", "SessionStart"}, raw, &out, "", nil))
	if !strings.Contains(out.String(), "systemMessage") || strings.Contains(out.String(), "permissionDecision") {
		t.Fatalf("misclassified session failure %s", out.String())
	}
}
