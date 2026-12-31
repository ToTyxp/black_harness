package system_test

import (
	"bytes"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"
)

// TestRuntimeHookObserverInput verifies the Go producer's public daily JSONL.
// The separate original Observer acceptance additionally checks attribution.
func TestRuntimeHookObserverInput(t *testing.T) {
	dir := t.TempDir()
	repo, logs := filepath.Join(dir, "repo"), filepath.Join(dir, "logs")
	bin := filepath.Join(dir, "bbx-runtime-hook")
	build := exec.CommandContext(t.Context(), "go", "build", "-o", bin, "./assembly/cmd/bbx-runtime-hook")
	build.Dir = "../.."
	build.Env = []string{
		"HOME=" + dir, "PATH=" + os.Getenv("PATH"), "TMPDIR=" + dir,
		"GOCACHE=" + os.Getenv("GOCACHE"), "GOMODCACHE=" + os.Getenv("GOMODCACHE"),
		"CGO_ENABLED=0", "GOTOOLCHAIN=local", "GOPROXY=off", "GOWORK=off", "GOENV=off", "GOFLAGS=-mod=readonly -buildvcs=false",
	}
	if data, err := build.CombinedOutput(); err != nil {
		t.Fatalf("build: %v %s", err, data)
	}
	env := []string{"HOME=" + dir, "TMPDIR=" + dir, "PATH=" + os.Getenv("PATH"), "GIT_CONFIG_NOSYSTEM=1",
		"CODEX_HOME=" + filepath.Join(dir, "codex"), "BBX_LOG_DIR=" + logs, "BBX_CONFIG_DIR=" + filepath.Join(dir, "config")}
	init := exec.CommandContext(t.Context(), "git", "init", "-q", "-b", "main", repo)
	init.Env = env
	if data, err := init.CombinedOutput(); err != nil {
		t.Fatalf("init: %v %s", err, data)
	}
	repo, err := filepath.EvalSymlinks(repo)
	if err != nil {
		t.Fatal(err)
	}

	post := func(result string) {
		t.Helper()
		input, err := json.Marshal(map[string]any{
			"workspace":  repo,
			"toolCall":   map[string]any{"name": "bbx_review", "args": map[string]string{"repo": repo}},
			"toolResult": result,
		})
		if err != nil {
			t.Fatal(err)
		}
		cmd := exec.CommandContext(t.Context(), bin, "--event", "PostToolUse")
		cmd.Dir, cmd.Env, cmd.Stdin = repo, env, bytes.NewReader(input)
		if data, err := cmd.CombinedOutput(); err != nil || len(data) != 0 {
			t.Fatalf("post %s: %q %v", result, data, err)
		}
	}
	journal := func() []byte {
		t.Helper()
		paths, err := filepath.Glob(filepath.Join(logs, "events", "*.jsonl"))
		if err != nil || len(paths) == 0 {
			t.Fatalf("daily files %v: %v", paths, err)
		}
		var data []byte
		for _, path := range paths {
			b, err := os.ReadFile(path)
			if err != nil {
				t.Fatal(err)
			}
			data = append(data, b...)
		}
		return data
	}

	const failure = `{"ok":false,"exit_code":19,"truncated":true,"preflight_event_id":"probe"}`
	post(`{"ok":true,"preflight_event_id":"probe"}`)
	post(failure)
	before := journal()
	post(failure)
	if !bytes.Equal(before, journal()) {
		t.Fatal("replaying a post failure rewrote the daily journal")
	}
	lines := bytes.Split(before, []byte{'\n'})
	if len(lines) != 3 || len(lines[2]) != 0 {
		t.Fatalf("expected two complete records: %q", before)
	}
	var ids [2]string
	for i, line := range lines[:2] {
		var row struct {
			ID        string `json:"event_id"`
			At        string `json:"ts"`
			Component string `json:"component"`
			Action    string `json:"action"`
			Ref       string `json:"preflight_event_id"`
			Key       string `json:"idempotency_key"`
			Exit      int    `json:"exit_code"`
			Anomaly   string `json:"anomaly_type"`
			Local     struct {
				Repo string `json:"repo"`
			} `json:"local_only"`
		}
		if err := json.Unmarshal(line, &row); err != nil {
			t.Fatal(err)
		}
		if _, err := time.Parse(time.RFC3339Nano, row.At); err != nil || row.ID == "" || row.Local.Repo != repo || row.Component != "runtime_hook" || row.Action != "post_tool_bbx" {
			t.Fatalf("invalid ownership or timestamp: %q", line)
		}
		ids[i] = row.ID
		if i == 0 && (row.Ref != "probe" || row.Key != "" || row.Exit != 0 || row.Anomaly != "NONE") {
			t.Fatalf("success: %q", line)
		}
		if i == 1 && (row.Ref != "" || row.Key != "post_error_probe" || row.Exit != 19 || row.Anomaly != "TOOL_EXEC_ERROR") {
			t.Fatalf("failure: %q", line)
		}
	}
	if ids[0] == ids[1] {
		t.Fatal("failure reused original event identity")
	}
}
