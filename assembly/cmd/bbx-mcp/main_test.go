package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"bbx-go/assembly/release"
	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/primitives/runtimeenv"
	"strconv"
)

func TestMCPMainContract(t *testing.T) {
	raw, err := os.ReadFile("../../../tests/fixtures/mcpmain.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct{ Cases []struct{ Input, Output any } }
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatal(err)
	}
	in, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer in.Close()
	for _, c := range fixture.Cases {
		if err := json.NewEncoder(w).Encode(c.Input); err != nil {
			t.Fatal(err)
		}
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	var out, diag bytes.Buffer
	launch(nil, in, &out, &diag, func(code int) { t.Fatalf("unexpected exit %d: %s", code, &diag) })
	frames := json.NewDecoder(&out)
	for _, c := range fixture.Cases {
		var got any
		if err := frames.Decode(&got); err != nil || !reflect.DeepEqual(got, c.Output) {
			t.Fatalf("got %v, want %v, err %v", got, c.Output, err)
		}
	}
	if err := frames.Decode(new(any)); err != io.EOF || diag.Len() != 0 {
		t.Fatalf("extra output %v %s", err, &diag)
	}
	// End-of-file without a pending frame must leave the process successful.
	args, stdin := os.Args, os.Stdin
	defer func() { os.Args, os.Stdin = args, stdin }()
	os.Args, os.Stdin = []string{"bbx-mcp"}, in
	main()
}

func TestProtocolArguments(t *testing.T) {
	for _, tc := range []struct {
		arg  string
		code int
		want string
	}{
		{"--help", 0, "protocol-version"},
		{"--protocol-version=old", 2, "invalid choice"},
		{"--protocol-version", 2, "needs an argument"},
		{"unknown", 2, "unrecognized arguments"},
	} {
		var out, diag bytes.Buffer
		code := 0
		launch([]string{tc.arg}, nil, &out, &diag, func(n int) { code = n })
		if code != tc.code || out.Len() != 0 || !strings.Contains(diag.String(), tc.want) {
			t.Errorf("%q: %d %q %q", tc.arg, code, &out, &diag)
		}
	}
}

func TestLaunchInputs(t *testing.T) {
	t.Setenv("BBX_RUNTIME_BIN", "/nonexistent")
	t.Setenv("UNRELATED", "must not be forwarded")
	env := runtimeEnvironment()
	if env["BBX_RUNTIME_BIN"] != "/nonexistent" || env["UNRELATED"] != "" {
		t.Fatal("unexpected runtime environment")
	}
	missing := func() (string, error) { return "", io.ErrUnexpectedEOF }
	for _, pair := range [][2]func() (string, error){{missing, os.Getwd}, {os.Executable, missing}} {
		if code, err := run(nil, nil, io.Discard, io.Discard, pair[0], pair[1]); code != 1 || err != io.ErrUnexpectedEOF {
			t.Fatalf("launch failure %d %v", code, err)
		}
	}
	in, err := os.Create(filepath.Join(t.TempDir(), "in"))
	if err != nil {
		t.Fatal(err)
	}
	in.Close()
	if code, err := run(nil, in, io.Discard, io.Discard, os.Executable, os.Getwd); code != 1 || err == nil {
		t.Fatalf("closed stdin: %d %v", code, err)
	}
}

func TestRuntimeEnvironmentHandoff(t *testing.T) {
	root := t.TempDir()
	t.Chdir(root)
	expected := map[string]string{
		"BBX_PROXY_HOST": "127.0.0.1", "BBX_PROXY_PORT": "18765", "TZ": "Asia/Shanghai",
		"XDG_CACHE_HOME": "xdg", "BBX_CONFIG_DIR": "cfg", "BBX_LOG_DIR": "logs", "BBX_CACHE_DIR": "cache",
		"CODEX_HOME": "code", "CODEX_BIN": filepath.Join(root, "missing"),
	}
	for key, value := range expected {
		t.Setenv(key, value)
	}
	denied := []string{"BBX_OUTPUT_PROFILE", "GIT_DIR", "BBX_UNRELATED", "HTTP_PROXY"}
	for _, key := range denied {
		t.Setenv(key, "unrelated")
	}
	env := runtimeEnvironment()
	for key, want := range expected {
		if env[key] != want {
			t.Errorf("missing or changed %s", key)
		}
	}
	for _, key := range denied {
		if _, ok := env[key]; ok {
			t.Errorf("unexpected %s", key)
		}
	}
	if err := runtimeenv.AnchorRuntimePaths(env); err != nil {
		t.Fatal(err)
	}
	for _, key := range []string{"BBX_CONFIG_DIR", "BBX_LOG_DIR", "BBX_CACHE_DIR", "CODEX_HOME"} {
		if env[key] != filepath.Join(root, expected[key]) {
			t.Errorf("lost launch directory for %s", key)
		}
	}
	if env["XDG_CACHE_HOME"] != expected["XDG_CACHE_HOME"] {
		t.Error("changed literal XDG override")
	}
}

func TestReleaseHostTimeoutOnly(t *testing.T) {
	root := filepath.Join(t.TempDir(), "bbx-runtime")
	entry := filepath.Join(root, "bin", "bbx-mcp")
	if err := os.MkdirAll(filepath.Dir(entry), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(entry, nil, 0555); err != nil {
		t.Fatal(err)
	}
	location := func() (string, error) { return entry, nil }
	missing := func() (string, error) { return "", io.ErrUnexpectedEOF }
	noWorkspace := func() (string, error) { t.Fatal("unexpected workspace access"); return "", nil }
	args := []string{release.HostTimeoutProbe}
	var out bytes.Buffer
	if code, err := run(args, nil, &out, io.Discard, missing, noWorkspace); code != 1 || !errors.Is(err, io.ErrUnexpectedEOF) {
		t.Fatal(code, err)
	}
	if code, err := run(args, nil, &out, io.Discard, location, noWorkspace); code != 1 || err == nil || out.Len() != 0 {
		t.Fatal(code, err, out.String())
	}
	if err := release.ExportPolicies(root); err != nil {
		t.Fatal(err)
	}
	if code, err := run(args, nil, &out, io.Discard, location, noWorkspace); code != 0 || err != nil || out.String() != strconv.Itoa(mcp.DefaultTimeouts().HostSec)+"\n" {
		t.Fatal(code, err, out.String())
	}
	reader, writer := io.Pipe()
	defer writer.Close()
	if err := reader.Close(); err != nil {
		t.Fatal(err)
	}
	if code, err := run(args, nil, writer, io.Discard, location, noWorkspace); code != 1 || err == nil {
		t.Fatal(code, err)
	}
	for _, argv := range [][]string{{release.HostTimeoutProbe, root}, {release.HostTimeoutProbe + "=" + root}, {release.HostTimeoutProbe, "--protocol-version", "x"}} {
		out.Reset()
		if code, err := run(argv, nil, &out, io.Discard, location, noWorkspace); code != 2 || err == nil || out.Len() != 0 {
			t.Fatalf("unexpected probe invocation: %q, %d %v", argv, code, err)
		}
	}
}
