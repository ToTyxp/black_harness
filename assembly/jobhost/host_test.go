package jobhost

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
	"time"

	"bbx-go/contracts/cli/receipt"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func framePipe(t *testing.T, frame string) *os.File {
	t.Helper()
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { r.Close() })
	if _, err := io.WriteString(w, frame); err != nil {
		t.Fatal(err)
	}
	w.Close()
	return r
}

func TestAuthorization(t *testing.T) {
	for _, frame := range []string{"", "GO", "NO\n", "GO\n"} {
		if got := awaitGO(framePipe(t, frame), time.Second); got != (frame == "GO\n") {
			t.Fatalf("%q: %v", frame, got)
		}
	}
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	if awaitGO(r, time.Millisecond) {
		t.Fatal("timeout authorized worker")
	}
	r.Close()
	if awaitGO(r, time.Second) {
		t.Fatal("closed pipe authorized worker")
	}
}

func TestRunAfterHandoff(t *testing.T) {
	f := frozen(t)
	encoded, err := json.Marshal(f.ArgvReceipt)
	if err != nil {
		t.Fatal(err)
	}
	args := []string{"--", f.Repo, string(encoded)}
	var diag bytes.Buffer
	if got := Main(args, framePipe(t, "GO"), &diag, nil); got != 1 || diag.Len() != 0 {
		t.Fatalf("partial input: %d %s", got, &diag)
	}
	if got := Main([]string{"relative", "secret receipt"}, nil, &diag, nil); got != 2 || strings.Contains(diag.String(), "secret") || !strings.Contains(diag.String(), "INVALID_ARGUMENTS") {
		t.Fatalf("parser: %d %s", got, &diag)
	}
	rt := tempRuntime(t)
	called := 0
	rt.OCC = camp{run: func(repo string, r worktree.SubmitResult) error {
		called++
		if repo != f.Repo || !reflect.DeepEqual(r, f.Cases[1].Receipt) {
			t.Fatalf("camp %q %#v", repo, r)
		}
		return nil
	}}
	rt.OpenWriter = func(config, snapshot string) (*os.File, error) { return os.Create(filepath.Join(snapshot, "lock")) }
	diag.Reset()
	build := func() (Runtime, error) { return rt, nil }
	if got := Main(args, framePipe(t, authorization), &diag, build); got != 0 || called != 1 || diag.Len() != 0 {
		t.Fatalf("run: %d %d %s", got, called, &diag)
	}
	rt.OpenWriter = func(string, string) (*os.File, error) { return nil, os.ErrPermission }
	if got := Main(args, framePipe(t, authorization), &diag, build); got != 1 || called != 1 || !strings.Contains(diag.String(), internalError) {
		t.Fatalf("lock error: %d %d %s", got, called, &diag)
	}
	if _, err := run(f.Repo, string(encoded), func() (Runtime, error) { return rt, os.ErrNotExist }); err != os.ErrNotExist {
		t.Fatal(err)
	}
	for _, input := range []string{"{", "{}"} {
		if key, err := run(f.Repo, input, nil); key != redacted || err == nil {
			t.Fatalf("%s %v", key, err)
		}
	}
}

func TestDiagnosticsRedactDetails(t *testing.T) {
	f := frozen(t)
	result := f.Cases[1].Receipt
	result.Tickets = result.Tickets[:1]
	compact, err := receipt.CompactSubmitResult(result)
	if err != nil {
		t.Fatal(err)
	}
	data, err := json.Marshal(compact)
	if err != nil {
		t.Fatal(err)
	}
	rt := tempRuntime(t)
	build := func() (Runtime, error) { return rt, nil }
	failure := vocab.NewError("job", "STALE_GENERATION", "private details")
	failure.ExitCode = 3
	rt.OCC = camp{run: func(string, worktree.SubmitResult) error { return failure }}
	var diag bytes.Buffer
	code := Main([]string{f.Repo, string(data)}, framePipe(t, authorization), &diag, build)
	if code != 3 || !strings.Contains(diag.String(), "STALE_GENERATION") || !strings.Contains(diag.String(), "l1") || strings.Contains(diag.String(), "private") {
		t.Fatalf("%d %s", code, &diag)
	}
	failure.ExitCode = 0
	failure.Code = "BAD\nprivate"
	diag.Reset()
	if code := failureCode(&diag, "/private", failure); code != 1 || strings.Contains(diag.String(), "private") || !strings.Contains(diag.String(), internalError) || !strings.Contains(diag.String(), redacted) {
		t.Fatalf("redaction: %d %s", code, &diag)
	}
	diag.Reset()
	if code := failureCode(&diag, "l2", errors.New("private")); code != 1 || strings.Contains(diag.String(), "private") {
		t.Fatalf("leaked %s", &diag)
	}
}
