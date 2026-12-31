package codexproject

import (
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"bbx-go/contracts/primitives/jsonstrict"
)

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}
func reject(t *testing.T, err error) {
	t.Helper()
	if err == nil {
		t.Fatal("unexpected success")
	}
}

func projectCases(t *testing.T, name string) []any {
	t.Helper()
	data, err := os.ReadFile("../../tests/fixtures/" + name + ".json")
	must(t, err)
	fixture, err := jsonstrict.Decode(data)
	must(t, err)
	cases := fixture.(map[string]any)["cases"].([]any)
	if len(cases) == 0 {
		t.Fatal("missing fixtures")
	}
	return cases
}

func TestCodexProfileContract(t *testing.T) {
	for _, raw := range projectCases(t, "codexprofile") {
		c := raw.(map[string]any)
		if groups, ok := c["groups"].(map[string]any); ok {
			repo, current := c["repo"].(string), c["current"].(string)
			got := ProjectHooks(repo, current)
			for event, spec := range groups {
				expected := spec.(map[string]any)["hooks"].([]any)[0].(map[string]any)
				argv := expected["argv"].([]any)
				if argv[2] != current+"/bbx-runtime/assembly/codex_hook.py" || argv[3] != "--event" || argv[4] != event || argv[5] != "--repo" || argv[6] != repo {
					t.Fatalf("source operands changed: %v", argv)
				}
				delete(expected, "argv")
				expected["command"] = quote(current+"/"+Entry) + " --event " + event + " --repo " + quote(repo)
			}
			if !reflect.DeepEqual(got, groups) {
				t.Fatalf("profile %v want %v", got, groups)
			}
			continue
		}
		var data []byte
		if value, ok := c["config"].(string); ok {
			data = []byte(value)
		}
		got, err := ParseConfig(data)
		if msg, failed := c["error"]; failed {
			if err == nil || err.Error() != msg {
				t.Errorf("config %s error %v want %q", data, err, msg)
			}
		} else if err != nil || !reflect.DeepEqual(got, c["want"]) {
			t.Errorf("config %s got %v %v", data, got, err)
		}
	}
	if quote("/A B/C's") != `'/A B/C'"'"'s'` {
		t.Fatal("incorrect POSIX quoting")
	}
}

func TestHookPairValidation(t *testing.T) {
	old := ProjectHooks("/old loc's", "/previous")
	fresh := ProjectHooks("/repo", "/current")
	pair := map[string]any{SessionStart: []any{old[SessionStart]}, PreToolUse: []any{old[PreToolUse]}}
	_, _, err := inspect(pair, fresh, false)
	reject(t, err)
	enabled, repaired, err := inspect(pair, fresh, true)
	if !enabled || !repaired || err != nil {
		t.Fatalf("repair failed %v %v %v", enabled, repaired, err)
	}
	enabled, repaired, err = inspect(pair, fresh, false)
	if !enabled || repaired || err != nil {
		t.Fatal("pair not stable")
	}
	for _, bad := range []any{1, []any{true}, []any{map[string]any{"hooks": []any{nil}}}, []any{old[SessionStart]}, []any{fresh[PreToolUse], fresh[PreToolUse]}} {
		_, _, err := inspect(map[string]any{PreToolUse: bad}, fresh, true)
		reject(t, err)
	}
	for _, mutate := range []func(map[string]any){
		func(m map[string]any) { delete(m, "type") },
		func(m map[string]any) { delete(m, "timeout"); m["extra"] = true },
		func(m map[string]any) { m["command"] = Entry },
		func(m map[string]any) { m["command"] = "/" + Entry + " --event PreToolUse --repo /demo extra" },
	} {
		row := ProjectHooks("/a", "/c")[PreToolUse].(map[string]any)
		mutate(row["hooks"].([]any)[0].(map[string]any))
		_, _, err := inspect(map[string]any{PreToolUse: []any{row}}, fresh, true)
		reject(t, err)
	}
	_, _, err = inspect(map[string]any{PreToolUse: []any{fresh[PreToolUse]}}, fresh, true)
	if err == nil || !strings.Contains(err.Error(), "Incomplete") {
		t.Fatalf("single hook: %v", err)
	}
	custom := map[string]any{"hooks": []any{map[string]any{"command": "other"}}}
	if enabled, _, err := inspect(map[string]any{"X": []any{custom}}, fresh, true); err != nil || enabled {
		t.Fatal("treated unrelated hook as managed")
	}
}

func TestProfileRequiresPrimaryCheckout(t *testing.T) {
	repo := t.TempDir()
	file := filepath.Join(repo, Hooks)
	current := filepath.Join(repo, "current")
	if IsEnabled(repo, current) || MainCheckout(repo, filepath.Dir(repo)) {
		t.Fatal("not a checkout")
	}
	must(t, os.Mkdir(filepath.Join(repo, ".git"), 0700))
	must(t, os.Symlink("unknown", filepath.Dir(file)))
	if IsEnabled(repo, current) {
		t.Fatal("accepted symlink")
	}
	must(t, os.Remove(filepath.Dir(file)))
	must(t, os.MkdirAll(filepath.Dir(file), 0700))
	must(t, os.Mkdir(file, 0700))
	if IsEnabled(repo, current) {
		t.Fatal("accepted directory")
	}
	must(t, os.Remove(file))
	must(t, os.WriteFile(file, []byte("bad"), 0600))
	if IsEnabled(repo, current) {
		t.Fatal("accepted bad config")
	}
}

func TestProfileRejectsLegacyRegistration(t *testing.T) {
	repo := t.TempDir()
	must(t, os.Mkdir(filepath.Join(repo, ".git"), 0700))
	if IsEnabled(repo, "/current") {
		t.Fatal("missing pair")
	}
	dir := filepath.Join(repo, ".codex")
	must(t, os.Mkdir(dir, 0700))
	file := filepath.Join(repo, Hooks)
	data := []byte(`{"hooks":{"PreToolUse":[{"hooks":[{"command":"/old/bbx-runtime/assembly/codex_hook.py --event PreToolUse"}]}]}}`)
	must(t, os.WriteFile(file, data, 0600))
	if IsEnabled(repo, "/current") {
		t.Fatal("claimed legacy hooks")
	}
	cfg, err := ParseConfig(data)
	must(t, err)
	_, _, err = inspect(cfg["hooks"].(map[string]any), ProjectHooks(repo, "/current"), true)
	if err == nil || !strings.Contains(err.Error(), "Conflicting") {
		t.Fatal("rewrote legacy registration")
	}
}
