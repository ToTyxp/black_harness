package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestRuntimeHookCommand(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("BBX_CONFIG_DIR", filepath.Join(home, "config"))
	t.Setenv("BBX_LOG_DIR", filepath.Join(home, "logs"))
	data, err := os.ReadFile("../../../tests/fixtures/runtimehookcmd.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Args        []string
			Raw, Stdout string
			Status      int
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatalf("hook command fixture %v", err)
	}
	for _, c := range fixture.Cases {
		var out, diag bytes.Buffer
		status := 0
		run(c.Args, strings.NewReader(c.Raw), &out, &diag, func(code int) { status = code })
		if status != c.Status || out.String() != c.Stdout || diag.Len() != 0 {
			t.Errorf("%v: status %d output %q diagnostic %q want %d %q", c.Args, status, out.String(), diag.String(), c.Status, c.Stdout)
		}
	}
}

func TestMainArgumentFailureAndOutputError(t *testing.T) {
	capture, err := os.CreateTemp(t.TempDir(), "stdout")
	if err != nil {
		t.Fatal(err)
	}
	args, out := os.Args, os.Stdout
	t.Cleanup(func() { os.Args, os.Stdout = args, out })
	os.Args = []string{"bbx-runtime-hook"}
	os.Stdout = capture
	main()
	if err := capture.Close(); err != nil {
		t.Fatal(err)
	}
	saved, err := os.ReadFile(capture.Name())
	if err != nil || !bytes.Contains(saved, []byte("HOOK_FAIL_CLOSED")) {
		t.Fatalf("main %q %v", saved, err)
	}
	var diag bytes.Buffer
	status := 0
	run(nil, nil, capture, &diag, func(code int) { status = code })
	if status != 1 || diag.Len() == 0 {
		t.Fatalf("closed output status %d, diagnostic %q", status, diag.String())
	}
}

func TestBuildFailurePreventsPartialBinding(t *testing.T) {
	rt, err := bind(nil, os.ErrPermission)
	if err != os.ErrPermission || rt.Guard != nil || rt.Ledger != nil || rt.BranchBinding != nil {
		t.Fatalf("partial runtime %v %v", rt, err)
	}
}
