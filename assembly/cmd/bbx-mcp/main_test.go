package main

import (
	"bytes"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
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
