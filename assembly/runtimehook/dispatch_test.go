package runtimehook

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"os"
	"strings"
	"testing"
	"testing/iotest"

	"bbx-go/contracts/ports/guard"
	"bbx-go/vocab"
)

func TestHookDispatchContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/hookdispatch.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Args                        []string
			Action, Reason, Raw, Stdout string
			Status                      int
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatalf("dispatch fixture %v", err)
	}
	for i, c := range fixture.Cases {
		var out bytes.Buffer
		err := Run(c.Args, strings.NewReader(c.Raw), &out, func() (Runtime, error) {
			return Runtime{Guard: &hookGuard{verdict: guard.GuardVerdict{Action: guard.VerdictAction(c.Action), Reason: c.Reason}}, Ledger: &hookRecorder{}}, nil
		})
		if err != nil || c.Status != 0 || out.String() != c.Stdout {
			t.Errorf("case %d out %q err %v want %q", i, out.String(), err, c.Stdout)
		}
	}
}

func TestHookDispatchFailures(t *testing.T) {
	var out bytes.Buffer
	failure := errors.New("private failure details")
	failBuild := func() (Runtime, error) { return Runtime{}, failure }
	if err := Run([]string{"--event", postTool}, nil, &out, failBuild); err != failure || out.Len() != 0 {
		t.Fatal("post silently dropped failure")
	}
	if err := Run([]string{"--event", stop}, nil, &out, failBuild); err != nil || out.Len() != 0 {
		t.Fatal("stop propagated error")
	}
	for _, tc := range []struct {
		err  error
		kind string
	}{
		{failure, "RuntimeError"},
		{vocab.NewError("guard", "UNAVAILABLE", "private"), "BbxError"},
		{&os.PathError{Op: "read", Path: "private", Err: os.ErrNotExist}, "FileNotFoundError"},
	} {
		out.Reset()
		err := Run([]string{"--event", preTool}, iotest.ErrReader(tc.err), &out, func() (Runtime, error) { return Runtime{}, nil })
		if err != nil || !strings.Contains(out.String(), "HOOK_FAIL_CLOSED: PreToolUse failed ("+tc.kind+")") || strings.Contains(out.String(), "private") {
			t.Errorf("pre output %q err %v", out.String(), err)
		}
	}
	out.Reset()
	err := Run([]string{"--event", preTool}, strings.NewReader(`{"toolCall":{"name":"probe"}}`), &out, func() (Runtime, error) { return Runtime{Guard: &hookGuard{err: failure}}, nil })
	if err != nil || !strings.Contains(out.String(), "RuntimeError") {
		t.Fatalf("unexpected guard failure %q %v", out.String(), err)
	}
	if err := Run(nil, nil, io.Discard, func() (Runtime, error) { t.Fatal("built runtime before checking arguments"); return Runtime{}, nil }); err != nil {
		t.Fatal(err)
	}
}
