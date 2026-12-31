package main

import (
	"bbx-go/assembly/confirmation"
	"bbx-go/assembly/container"
	"bytes"
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestCodexHookCommand(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("CODEX_HOME", filepath.Join(home, "codex"))
	if err := os.MkdirAll(filepath.Join(home, "project", ".git"), 0700); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile("../../../tests/fixtures/codexhookcmd.json")
	if err != nil {
		t.Fatal(err)
	}
	var frozen struct {
		Cases []struct {
			Args        []string
			Raw, Stdout string
			Status      int
		}
	}
	if err := json.Unmarshal(bytes.ReplaceAll(data, []byte("$ROOT"), []byte(home)), &frozen); err != nil || len(frozen.Cases) == 0 {
		t.Fatalf("fixture %v", err)
	}
	for _, c := range frozen.Cases {
		var out bytes.Buffer
		status := 0
		run(c.Args, strings.NewReader(c.Raw), &out, func(code int) { status = code })
		if status != c.Status || out.String() != c.Stdout {
			t.Errorf("%v: %d %q want %d %q", c.Args, status, out.String(), c.Status, c.Stdout)
		}
	}
}

func TestMainOutsideRegistration(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	f, err := os.CreateTemp(home, "out")
	if err != nil {
		t.Fatal(err)
	}
	args, out := os.Args, os.Stdout
	t.Cleanup(func() { os.Args, os.Stdout = args, out })
	os.Args = []string{"bbx-codex-hook"}
	os.Stdout = f
	main()
	if err := f.Close(); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(f.Name())
	if err != nil || !bytes.Contains(data, []byte("permissionDecisionReason")) {
		t.Fatalf("expected denial %s %v", data, err)
	}
	status := 0
	run(nil, nil, f, func(code int) { status = code })
	if status != 1 {
		t.Fatalf("broken writer returned %d", status)
	}
}

func TestRuntimeBinding(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	t.Setenv("BBX_LOG_DIR", t.TempDir())
	t.Setenv("BBX_CONFIG_DIR", t.TempDir())
	t.Setenv("CODEX_HOME", t.TempDir())
	rt, err := build()
	if err != nil || rt.Guard == nil || rt.Ledger == nil || rt.BranchBinding == nil {
		t.Fatalf("runtime assembly %v", err)
	}
	if rt.Dialog != nil {
		t.Fatal("unexpected dialog in isolated command configuration")
	}
	rt, err = bind(nil, os.ErrPermission)
	if err != os.ErrPermission || rt.Guard != nil {
		t.Fatal("failed runtime partially bound")
	}
	inert := &container.RuntimeContainer{}
	rt, err = bind(inert, nil)
	if err != nil || rt.Dialog.ConfirmOperation("offline") != confirmation.Unavailable {
		t.Fatal("missing host confirmation must not grant access")
	}
	inert.Dialog = func(ctx context.Context, message string, timeout int) (string, error) { return "denied", nil }
	rt, err = bind(inert, nil)
	if err != nil || rt.Dialog.ConfirmOperation("offline") != confirmation.Denied {
		t.Fatal("host denial lost")
	}
}
