package main

import (
	"bbx-go/contracts/primitives/runtimeenv"
	"bytes"
	"encoding/json"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
)

func fixture(t *testing.T) string {
	t.Helper()
	home := runtimeenv.ResolveCanonicalPath(t.TempDir())
	t.Setenv("HOME", home)
	t.Setenv("BBX_RELEASES_DIR", filepath.Join(home, ".gemini-codex-runs", "releases"))
	cmd := exec.Command("git", "init", "-q", "-b", "main", filepath.Join(home, "repo"))
	cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "HOME=" + home, "GIT_CONFIG_NOSYSTEM=1"}
	if err := cmd.Run(); err != nil {
		t.Fatal(err)
	}
	return home
}

func TestCodexModeCommand(t *testing.T) {
	home := fixture(t)
	data, err := os.ReadFile("../../../tests/fixtures/codexmode.json")
	if err != nil {
		t.Fatal(err)
	}
	var frozen struct {
		Cases []struct {
			Args     []string
			Code     int
			Out, Err string
		}
	}
	if err := json.Unmarshal(bytes.ReplaceAll(data, []byte("$ROOT"), []byte(home)), &frozen); err != nil || len(frozen.Cases) == 0 {
		t.Fatalf("fixture %v", err)
	}
	for _, c := range frozen.Cases {
		var out, diag bytes.Buffer
		status := 0
		launch(c.Args, &out, &diag, func(code int) { status = code })
		if status != c.Code || out.String() != c.Out || diag.String() != c.Err {
			t.Errorf("%v: %d %q %q want %d %q %q", c.Args, status, out.String(), diag.String(), c.Code, c.Out, c.Err)
		}
	}
}

func TestMainStatusAndBrokenWriter(t *testing.T) {
	home := fixture(t)
	args, stdout := os.Args, os.Stdout
	t.Cleanup(func() { os.Args, os.Stdout = args, stdout })
	file, err := os.CreateTemp(home, "status")
	if err != nil {
		t.Fatal(err)
	}
	os.Args = []string{"bbx-codex-mode", "status", "--", filepath.Join(home, "repo")}
	os.Stdout = file
	main()
	if err := file.Close(); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(file.Name())
	if err != nil || !bytes.Contains(data, []byte(`"ok": true`)) {
		t.Fatalf("status %q %v", data, err)
	}
	status := 0
	launch(os.Args[1:], file, io.Discard, func(code int) { status = code })
	if status != 1 {
		t.Fatalf("broken writer status %d", status)
	}
}
