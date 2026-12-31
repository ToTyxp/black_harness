package securityguard

import (
	"encoding/json"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/ports/guard"
	"bbx-go/vocab"
)

func turnFixture(t *testing.T) string {
	t.Helper()
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("PATH", "/usr/bin:/bin")
	for _, name := range []string{"work/.jj", "repo", "tmp"} {
		if err := os.MkdirAll(filepath.Join(home, name), 0700); err != nil {
			t.Fatal(err)
		}
	}
	return home
}

func TestTurnSandboxContract(t *testing.T) {
	t.Setenv("CODEX_HOME", "")
	home := turnFixture(t)
	data, err := os.ReadFile("../../tests/fixtures/guard_sandbox.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct{ Cases []guard.TurnSandboxPolicy }
	if err = json.Unmarshal([]byte(strings.ReplaceAll(string(data), "{HOME}", home)), &fixture); err != nil {
		t.Fatal(err)
	}
	for _, want := range fixture.Cases {
		req := guard.TurnSandboxRequest{Role: want.Role, Sandbox: want.Sandbox, Repo: home + "/repo", CWD: home + "/work", TurnTmp: want.TurnTmp}
		got, err := ResolveTurnSandbox(req)
		if err != nil || !reflect.DeepEqual(got, want) {
			t.Fatalf("%s got %+v, %v; want %+v", want.ProfileName, got, err, want)
		}
		t.Run(want.ProfileName+"/environment", func(t *testing.T) {
			extra := additionalCodexRoots(t)
			overridden := want
			overridden.DeniedRoots = slices.Concat(want.DeniedRoots, extra)
			overridden.Filesystem = maps.Clone(want.Filesystem)
			for _, path := range extra {
				overridden.Filesystem[path] = "none"
			}
			slices.Sort(overridden.DeniedRoots)
			got, err := ResolveTurnSandbox(req)
			if err != nil || !reflect.DeepEqual(got, overridden) {
				t.Fatalf("%s environment policy %+v, %v; want %+v", want.ProfileName, got, err, overridden)
			}
		})
	}
}

func TestTurnSandboxRefusals(t *testing.T) {
	home := turnFixture(t)
	cwd, repo, tmp := home+"/work", home+"/repo", home+"/tmp"
	config := home + "/cfg"
	if err := os.Mkdir(config, 0700); err != nil {
		t.Fatal(err)
	}
	invalid := "relative"
	if err := os.WriteFile(filepath.Join(config, vocab.ApprovalPolicyFilename), []byte("{}{}"), 0600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("BBX_SMOKE_TMPDIR", home+"/smoke")
	t.Setenv("CODEX_BIN", home+"/tool/bin")
	t.Setenv("BBX_RUNTIME_BIN", home+"/runtime")
	for _, tc := range []struct {
		role, mode, cwd, repo string
		tmp, config           *string
		reason                string
	}{
		{"worker", "cow", cwd, repo, &tmp, nil, "Unsupported"},
		{"exec", "cow", cwd, repo, nil, nil, "turn_tmp requires"},
		{"exec", "cow", cwd, repo, &tmp, &config, "Invalid approval policy"},
		{"exec", "cow", cwd, repo, &tmp, &invalid, "config_dir requires"},
		{"exec", "cow", "/", repo, &tmp, nil, "cwd cannot"},
		{"exec", "cow", cwd, "x", &tmp, nil, "repo requires"},
		{"worker", "readonly", repo, repo, nil, nil, "must be isolated"},
		{"worker", "readonly", cwd, repo, &tmp, nil, "cannot use a writable"},
		{"exec", "cow", repo, repo, &tmp, nil, "overlaps the host"},
		{"exec", "cow", home + "/.ssh", repo, &tmp, nil, "under a protected root"},
		{"exec", "cow", cwd, repo, &cwd, nil, "turn_tmp overlaps"},
	} {
		req := guard.TurnSandboxRequest{Role: tc.role, Sandbox: tc.mode, CWD: tc.cwd, Repo: tc.repo, TurnTmp: tc.tmp, ConfigDir: tc.config}
		if _, err := ResolveTurnSandbox(req); err == nil || !strings.Contains(err.Error(), tc.reason) {
			t.Errorf("%+v => %v", tc, err)
		}
	}
	for _, shared := range []string{os.Getenv("TMPDIR"), home + "/tool", home + "/runtime/cache", home + "/smoke/local", "/tmp/worker"} {
		req := guard.TurnSandboxRequest{Role: "exec", Sandbox: "cow", CWD: cwd, Repo: repo, TurnTmp: &shared}
		if _, err := ResolveTurnSandbox(req); err == nil || err.Error() != "turn_tmp overlaps a protected or shared directory" {
			t.Errorf("%s: %v", shared, err)
		}
	}
	if _, _, err := turnRoots("bad\x00", "", guard.TurnSandboxRequest{}); err == nil {
		t.Fatal("invalid host accepted")
	}
	if !overlaps("bad\x00", cwd) || !overlaps(cwd, "bad\x00") {
		t.Fatal("unresolvable overlap accepted")
	}
}

func TestLocalDenyPrecedence(t *testing.T) {
	home := turnFixture(t)
	config := home + "/cfg"
	if err := os.Mkdir(config, 0700); err != nil {
		t.Fatal(err)
	}
	tmp := home + "/tmp"
	req := guard.TurnSandboxRequest{Role: "exec", Sandbox: "cow", CWD: home + "/.gemini", Repo: home + "/repo", TurnTmp: &tmp, ConfigDir: &config, ProfileName: "sample"}
	p, err := ResolveTurnSandbox(req)
	if err != nil || p.ProfileName != "sample" || !p.AllowGitWrite || p.Filesystem[home+"/.gemini/antigravity/brain"] != "read" {
		t.Fatal(p, err)
	}
	if err = os.WriteFile(filepath.Join(config, vocab.ApprovalPolicyFilename), []byte(`{"deny_roots":[".git","antigravity"]}`), 0600); err != nil {
		t.Fatal(err)
	}
	p, err = ResolveTurnSandbox(req)
	if err != nil || p.GitDirAccess != "none" || p.AllowGitWrite {
		t.Fatal(p, err)
	}
	if _, ok := p.Filesystem[home+"/.gemini/antigravity/brain"]; ok {
		t.Fatal("more specific rule overrode denied ancestor")
	}
}
