package cli_test

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"syscall"
	"testing"

	"bbx-go/assembly/cli"
	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/ports/runner"
	"bbx-go/vocab"
)

type runLedger struct {
	ledger.FactLedgerPort
	rows []ledger.FactEventInput
}

func (l *runLedger) AppendEvent(event ledger.FactEventInput) (vocab.EventID, error) {
	l.rows = append(l.rows, event)
	return "evt_20000101_abcdabcdabcd", nil
}

func isolatedCLI(t *testing.T) *container.RuntimeContainer {
	t.Helper()
	root := t.TempDir()
	t.Setenv("HOME", root)
	t.Setenv("BBX_CONFIG_DIR", filepath.Join(root, "cfg"))
	t.Setenv("BBX_LOG_DIR", filepath.Join(root, "logs"))
	t.Setenv("BBX_OUTPUT_PROFILE", "cli")
	return &container.RuntimeContainer{RuntimeOptions: container.RuntimeOptions{ConfigDir: root, SnapshotRoot: root}, Ledger: &runLedger{}}
}

func dispatchResult(t *testing.T, rt *container.RuntimeContainer, argv []string, h cli.Handler) (map[string]any, int) {
	t.Helper()
	var out bytes.Buffer
	code := cli.Run(t.Context(), argv, strings.NewReader("input"), &out, func(context.Context, grammar.Namespace) (*container.RuntimeContainer, error) { return rt, nil }, h)
	var result map[string]any
	if err := json.Unmarshal(out.Bytes(), &result); err != nil {
		t.Fatal(argv, out.String(), err)
	}
	return result, code
}

func TestCLIDispatch(t *testing.T) {
	raw, err := os.ReadFile("../../tests/fixtures/clirun.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Handler, Exit int
			Failure       string
			Receipt       map[string]any
		}
	}
	if err = json.Unmarshal(raw, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatal(err)
	}
	for _, tc := range fixture.Cases {
		rt := isolatedCLI(t)
		got, status := dispatchResult(t, rt, []string{"bbx", "status"}, func(_ context.Context, r *container.RuntimeContainer, args grammar.Namespace, in io.Reader) (map[string]any, int, error) {
			data, err := io.ReadAll(in)
			if err != nil || string(data) != "input" || r != rt || args.Command != "status" || args.Values["output_profile"] != "cli" {
				t.Fatal(args, data, err)
			}
			switch tc.Failure {
			case "":
				return map[string]any{"ok": tc.Handler == 0, "sample": "fixed"}, tc.Handler, nil
			case "budget":
				err := vocab.NewError("budget", "BAD_LIMIT", "bad limit")
				err.ExitCode = 64
				return nil, 0, err
			default:
				return nil, 0, errors.New(tc.Failure)
			}
		})
		if status != tc.Exit || !reflect.DeepEqual(got, tc.Receipt) {
			t.Errorf("%+v: got %v code %d", tc, got, status)
		}
	}
}

func TestCLIParseBeforeConstruction(t *testing.T) {
	rt := isolatedCLI(t)
	for _, sample := range []struct {
		argv         []string
		code, detail string
	}{
		{[]string{"bbx", "gc"}, "INVALID_ARGUMENTS", "the following arguments are required: repo"},
		{[]string{"bbx", "status", "--history"}, "INVALID_ARGUMENTS", "status --history requires repo or --stats"},
		{[]string{"bbx", "update-spec", ".", "r", "s", "--patch=not_json"}, "INVALID_JSON", "Expecting value: line 1 column 1 (char 0)"},
		{[]string{"bbx", "submit", ".", "--branch=b", "--request-id=r", `--slices=[{"a":1,"a":2}]`}, "DUPLICATE_KEY", "Duplicate JSON key: a"},
	} {
		got, code := dispatchResult(t, rt, sample.argv, nil)
		if code != 2 || got["code"] != sample.code || got["error"] != sample.detail || got["preflight_event_id"] == nil {
			t.Errorf("%v: %v %d", sample.argv, got, code)
		}
	}
	var out bytes.Buffer
	if code := cli.Run(t.Context(), []string{"bbx", "status", "--help"}, nil, &out, nil, nil); code != 0 || !strings.HasPrefix(out.String(), "usage: bbx status ") {
		t.Fatal(code, out.String())
	}
	out.Reset()
	t.Setenv("BBX_OUTPUT_PROFILE", "unsupported")
	if code := cli.Run(t.Context(), []string{"bbx", "--help"}, nil, &out, nil, nil); code != 1 || !strings.Contains(out.String(), "Invalid BBX_OUTPUT_PROFILE") {
		t.Fatal(code, out.String())
	}
	out.Reset()
	if code := cli.Run(t.Context(), []string{"bbx", "review", ".", "--branch=feature"}, nil, &out, func(_ context.Context, args grammar.Namespace) (*container.RuntimeContainer, error) {
		if args.Values["branch"] != "feature" {
			t.Fatal(args)
		}
		return nil, errors.New("failed to construct")
	}, nil); code != 1 || !strings.Contains(out.String(), "failed to construct") {
		t.Fatal(code, out.String())
	}
}

func TestDispatchClassification(t *testing.T) {
	for _, sample := range []struct {
		code   string
		logged bool
	}{
		{"BAD_BRANCH", true}, {"PERMANENT_FAILURE", false},
	} {
		rt := isolatedCLI(t)
		got, code := dispatchResult(t, rt, []string{"bbx", "status"}, func(context.Context, *container.RuntimeContainer, grammar.Namespace, io.Reader) (map[string]any, int, error) {
			e := vocab.NewError("branch", sample.code, "test")
			e.ExitCode = 0
			return nil, 0, e
		})
		if code != 1 || got["code"] != sample.code || (got["preflight_event_id"] != nil) != sample.logged {
			t.Error(got, code)
		}
	}
}

type brokenOutput struct{}

func (brokenOutput) Write([]byte) (int, error) { return 0, syscall.EPIPE }

func TestDispatchBrokenPipe(t *testing.T) {
	rt := isolatedCLI(t)
	for _, args := range [][]string{{"bbx", "--help"}, {"bbx", "gc"}} {
		if got := cli.Run(t.Context(), args, nil, brokenOutput{}, nil, nil); got != 141 {
			t.Fatal(args, got)
		}
	}
	build := func(context.Context, grammar.Namespace) (*container.RuntimeContainer, error) { return rt, nil }
	status := cli.Run(t.Context(), []string{"bbx", "status"}, nil, io.Discard, build, func(context.Context, *container.RuntimeContainer, grammar.Namespace, io.Reader) (map[string]any, int, error) {
		return map[string]any{"invalid": make(chan int)}, 0, nil
	})
	if status != 1 {
		t.Fatal(status)
	}
}

func TestDispatchWriterScope(t *testing.T) {
	rt := isolatedCLI(t)
	rt.SnapshotRoot = filepath.Join(rt.ConfigDir, "releases", "revision", "bbx-runtime")
	if err := os.MkdirAll(rt.SnapshotRoot, 0700); err != nil {
		t.Fatal(err)
	}
	ok := func(context.Context, *container.RuntimeContainer, grammar.Namespace, io.Reader) (map[string]any, int, error) {
		return map[string]any{"ok": true}, 0, nil
	}
	argv := []string{"bbx", "gc", "."}
	if result, code := dispatchResult(t, rt, argv, ok); code != 0 || result["ok"] != true {
		t.Fatal(result, code)
	}
	argv = append(argv, "--apply")
	if result, code := dispatchResult(t, rt, argv, nil); code == 0 || result["ok"] != false {
		t.Fatal(result, code)
	}
	if err := os.Symlink("revision", filepath.Join(rt.ConfigDir, "releases", "current")); err != nil {
		t.Fatal(err)
	}
	if result, code := dispatchResult(t, rt, argv, ok); code != 0 || result["ok"] != true {
		t.Fatal(result, code)
	}
}

func TestCancelScope(t *testing.T) {
	rt := isolatedCLI(t)
	run := func(argv []string) (int, string) {
		var out bytes.Buffer
		code := cli.Run(t.Context(), argv, nil, &out, func(context.Context, grammar.Namespace) (*container.RuntimeContainer, error) { return rt, nil }, func(ctx context.Context, _ *container.RuntimeContainer, args grammar.Namespace, _ io.Reader) (map[string]any, int, error) {
			req := runner.NewTurnRequest(ctx, ".", ".", "fixed")
			if req.CancelCheck == nil || req.CancelCheck() {
				t.Fatal("unexpected initial cancellation")
			}
			if err := syscall.Kill(os.Getpid(), syscall.SIGTERM); err != nil {
				t.Fatal(err)
			}
			<-ctx.Done()
			if !req.CancelCheck() {
				t.Fatal("cancellation lost")
			}
			return map[string]any{"ok": false, "reason": "turn_cancelled"}, 130, nil
		})
		return code, out.String()
	}
	if code, out := run([]string{"bbx", "exec", ".", "--prompt-text=fixed"}); code != 130 || !strings.Contains(out, "turn_cancelled") {
		t.Fatal(code, out)
	}
	if code, out := run([]string{"bbx", "lead", ".", "--tier=flash", "--branch=feat/demo"}); code != 143 || out != "" {
		t.Fatal(code, out)
	}
}

func TestCLIConsumesProfileBeforeBuild(t *testing.T) {
	rt := isolatedCLI(t)
	t.Setenv("BBX_OUTPUT_PROFILE", "mcp")
	var out bytes.Buffer
	status := cli.Run(t.Context(), []string{"bbx", "wait", ".", "--branch=feat/test"}, nil, &out, func(_ context.Context, args grammar.Namespace) (*container.RuntimeContainer, error) {
		if _, present := os.LookupEnv("BBX_OUTPUT_PROFILE"); present || args.Values["output_profile"] != "mcp" {
			t.Fatal("output profile not scoped to dispatch")
		}
		return rt, nil
	}, func(_ context.Context, _ *container.RuntimeContainer, args grammar.Namespace, _ io.Reader) (map[string]any, int, error) {
		return map[string]any{"ok": true, "branch": args.Values["branch"]}, 0, nil
	})
	if status != 0 || !json.Valid(out.Bytes()) || !strings.Contains(out.String(), "feat/test") {
		t.Fatal(status, out.String())
	}
}

func TestCancellationThroughContainerClosures(t *testing.T) {
	for _, argv := range [][]string{{"bbx", "review", ".", "--branch=feat/test"}, {"bbx", "run", ".", "r", "s"}} {
		rt := isolatedCLI(t)
		var bound func() runner.TurnRequest
		var released bool
		build := func(ctx context.Context, _ grammar.Namespace) (*container.RuntimeContainer, error) {
			bound = func() runner.TurnRequest { return runner.NewTurnRequest(ctx, ".", ".", "request") }
			if check := bound().CancelCheck; check == nil || check() {
				t.Fatal("missing or already canceled at build")
			}
			return rt, nil
		}
		code := cli.Run(t.Context(), argv, nil, io.Discard, build, func(ctx context.Context, _ *container.RuntimeContainer, _ grammar.Namespace, _ io.Reader) (map[string]any, int, error) {
			defer func() { released = bound().CancelCheck() }()
			if err := syscall.Kill(os.Getpid(), syscall.SIGTERM); err != nil {
				t.Fatal(err)
			}
			<-ctx.Done()
			if !bound().CancelCheck() {
				t.Fatal("container missed request cancellation")
			}
			return map[string]any{"ok": false, "reason": "turn_cancelled"}, 130, nil
		})
		if code != 130 || !released {
			t.Fatal(argv, code, released)
		}
	}
}

func TestConstructionFailureRestoresCancellation(t *testing.T) {
	isolatedCLI(t)
	var observed context.Context
	var out bytes.Buffer
	status := cli.Run(t.Context(), []string{"bbx", "exec", ".", "--prompt-text=test"}, nil, &out, func(ctx context.Context, _ grammar.Namespace) (*container.RuntimeContainer, error) {
		observed = ctx
		return nil, errors.New("constructor failed")
	}, nil)
	if observed == nil || observed.Err() != context.Canceled || status != 1 || !strings.Contains(out.String(), "constructor failed") {
		t.Fatal(observed, status, out.String())
	}
	parent := t.Context()
	status = cli.Run(parent, []string{"bbx", "status"}, nil, io.Discard, func(ctx context.Context, _ grammar.Namespace) (*container.RuntimeContainer, error) {
		if ctx != parent {
			t.Fatal("signal context leaked to status")
		}
		return nil, errors.New("status failed")
	}, nil)
	if status != 1 {
		t.Fatal(status)
	}
}

func TestLeadCancellationReleasesBinding(t *testing.T) {
	rt := isolatedCLI(t)
	path := filepath.Join(rt.ConfigDir, "relay.lock")
	lock := func() *os.File {
		file, err := os.OpenFile(path, os.O_RDWR|os.O_CREATE, 0600)
		if err != nil {
			t.Fatal(err)
		}
		if err = syscall.Flock(int(file.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
			file.Close()
			t.Fatal(err)
		}
		return file
	}
	var out bytes.Buffer
	code := cli.Run(t.Context(), []string{"bbx", "lead", ".", "--tier=flash", "--branch=feat/demo"}, nil, &out, func(ctx context.Context, _ grammar.Namespace) (*container.RuntimeContainer, error) {
		if err := syscall.Kill(os.Getpid(), syscall.SIGTERM); err != nil {
			t.Fatal(err)
		}
		<-ctx.Done()
		return rt, nil
	}, func(ctx context.Context, _ *container.RuntimeContainer, _ grammar.Namespace, _ io.Reader) (map[string]any, int, error) {
		file := lock()
		defer file.Close()
		return nil, 1, ctx.Err()
	})
	if code != 143 || out.Len() != 0 {
		t.Fatal(code, out.String())
	}
	lock().Close()
}
