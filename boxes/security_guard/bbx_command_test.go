package securityguard_test

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"testing"

	security "bbx-go/boxes/security_guard"
	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/runtimeenv"
)

func TestGuardBBXContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_bbx.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		CWD   string
		Cases []struct {
			Command  string
			Expected *guard.ExtractedBbxCommand
		}
	}
	if err := json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	t.Setenv("PATH", t.TempDir())
	for _, tc := range f.Cases {
		if got := security.ClassifyBBXCommand(tc.Command, f.CWD); !reflect.DeepEqual(got, tc.Expected) {
			t.Errorf("%q got %+v want %+v", tc.Command, got, tc.Expected)
		}
	}
}

func TestGuardBBXHandoff(t *testing.T) {
	home := t.TempDir()
	releases := runtimeenv.ExpandHostUser(guardpolicy.GetGuardPolicy().Paths.RunsRoot, home) + "/releases"
	installed := runtimeenv.ExpandHostUser(runtimeenv.DefaultPluginsDir, home) + "/bbx-runtime/bin/bbx"
	target := releases + "/snapshot/bbx-runtime/bin/bbx"
	current := releases + "/current/bbx-runtime/bin/bbx"
	alias := home + "/other"
	for _, name := range []string{installed, target} {
		if err := os.MkdirAll(filepath.Dir(name), 0700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(target, nil, 0700); err != nil {
		t.Fatal(err)
	}
	for link, value := range map[string]string{releases + "/current": "snapshot", installed: target, alias: target} {
		if err := os.Symlink(value, link); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("PATH", filepath.Dir(installed))
	for _, name := range []string{target, current, installed, "bbx"} {
		parts := security.SplitCommands("MODE=x '"+name+"' status ./repo --history", home)
		got, err := security.ParseInvocation(parts, home, home)
		if err != nil || got == nil || !got.Trusted || !got.Prefixed || got.RepoOperand != "./repo" || len(got.EntryPaths) != 1 || got.Parsed == nil || got.Parsed.RepoPath != filepath.Join(home, "repo") {
			t.Errorf("installed entry %q: %+v, %v", name, got, err)
		}
	}
	for _, name := range []string{alias, home, home + "/missing", "python3 -B -- " + target} {
		if got, err := security.ParseInvocation(security.SplitCommands(name+" status .", home), home, home); got != nil || err != nil {
			t.Errorf("unexpected trust for %q: %+v, %v", name, got, err)
		}
	}
	if err := os.Remove(installed); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", t.TempDir())
	found, err := security.ParseInvocation(security.SplitCommands("bbx status", home), home, home)
	if err != nil || found == nil || found.Trusted || found.Parsed == nil || found.Parsed.Subcommand != "status" {
		t.Fatalf("unbound classification: %+v, %v", found, err)
	}
}

func TestGuardLegacyWordsAndInvalidOperands(t *testing.T) {
	script, python := security.BBXWords([]string{"/bin/python3.11", "-B", "-S", "--", "bbx.py", "status"})
	if python != "/bin/python3.11" || !slices.Equal(script, []string{"bbx.py", "status"}) {
		t.Fatal(script, python)
	}
	if parsed := security.ClassifyBBXCommand("bbx status \x00", "."); parsed != nil {
		t.Fatal(parsed)
	}
	for _, cmd := range []string{"bbx status /example/\x00", "/example/\x00 status"} {
		if got, err := security.ParseInvocation(security.SplitCommands(cmd, "/home"), "/example", "/home"); got != nil || err == nil {
			t.Errorf("invalid path %q: %+v %v", cmd, got, err)
		}
	}
}
