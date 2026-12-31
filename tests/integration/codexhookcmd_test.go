package integration

import (
	"bytes"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"testing"

	"bbx-go/assembly/codexproject"
	"bbx-go/contracts/primitives/runtimeenv"
)

// Exercise session context and rejected malformed requests only. This process
// never requests a host dialog. Repository, release and home are test-local.
func TestCodexHookBinary(t *testing.T) {
	home := runtimeenv.ResolveCanonicalPath(t.TempDir())
	repo := filepath.Join(home, "project")
	env := []string{"PATH=" + os.Getenv("PATH"), "GIT_CONFIG_NOSYSTEM=1"}
	for key, value := range map[string]string{
		"HOME": home, "TMPDIR": home, "BBX_RELEASES_DIR": filepath.Join(home, "releases"),
		"BBX_CONFIG_DIR": filepath.Join(home, "cfg"), "BBX_LOG_DIR": filepath.Join(home, "logs"),
		"CODEX_HOME": filepath.Join(home, "codex"), "CODEX_BIN": filepath.Join(home, "not-installed"),
	} {
		t.Setenv(key, value)
		env = append(env, key+"="+value)
	}
	releases := runtimeenv.ResolveReleasesDir(nil)
	snap := filepath.Join(releases, "active")
	bin := filepath.Join(snap, codexproject.Entry)
	prompt := filepath.Join(snap, codexproject.Prompt)
	for _, path := range []string{bin, prompt} {
		if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(prompt, []byte("isolated coordinator rules"), 0444); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("active", filepath.Join(releases, "current")); err != nil {
		t.Fatal(err)
	}
	build := exec.Command("go", "build", "-o", bin, "./assembly/cmd/bbx-codex-hook")
	build.Dir = "../.."
	build.Env = []string{"GOENV=off", "GOWORK=off", "GOPROXY=off", "GOTOOLCHAIN=local", "CGO_ENABLED=0", "GOFLAGS=-mod=readonly -buildvcs=false"}
	for _, key := range []string{"PATH", "HOME", "TMPDIR", "GOCACHE", "GOMODCACHE", "GOPATH"} {
		if value, ok := os.LookupEnv(key); ok {
			build.Env = append(build.Env, key+"="+value)
		}
	}
	if data, err := build.CombinedOutput(); err != nil {
		t.Fatalf("hook build %v: %s", err, data)
	}
	if err := os.Chmod(bin, 0555); err != nil {
		t.Fatal(err)
	}

	init := exec.Command("git", "init", "-q", "-b", "main", repo)
	init.Env = env
	if err := init.Run(); err != nil {
		t.Fatal(err)
	}
	if _, err := codexproject.Manage("enable", repo); err != nil {
		t.Fatal(err)
	}
	for _, payload := range []map[string]any{
		{"hook_event_name": "PreToolUse", "session_id": "S", "cwd": repo, "tool_name": "Bash", "tool_input": nil},
		{"hook_event_name": "PreToolUse", "session_id": "", "cwd": repo, "tool_name": "read", "tool_input": map[string]any{}},
	} {
		input, err := json.Marshal(payload)
		if err != nil {
			t.Fatal(err)
		}
		cmd := exec.Command(bin, "--event", "PreToolUse", "--repo", repo)
		cmd.Env = env
		cmd.Dir = repo
		cmd.Stdin = bytes.NewReader(input)
		out, err := cmd.Output()
		if err != nil || !bytes.Contains(out, []byte(`"permissionDecision": "deny"`)) {
			t.Fatalf("expected denial, got %q %v", out, err)
		}
	}
	for _, source := range []string{"startup", "subagent"} {
		input, err := json.Marshal(map[string]any{"hook_event_name": "SessionStart", "source": source, "session_id": "S", "cwd": repo})
		if err != nil {
			t.Fatal(err)
		}
		cmd := exec.Command(bin, "--event", "SessionStart", "--repo", repo)
		cmd.Env = env
		cmd.Dir = repo
		cmd.Stdin = bytes.NewReader(input)
		out, err := cmd.Output()
		if err != nil || (source == "startup" && !bytes.Contains(out, []byte("isolated coordinator rules"))) || (source == "subagent" && string(out) != "{}\n") {
			t.Fatalf("source %s: %q, %v", source, out, err)
		}
	}
}
