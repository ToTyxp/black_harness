package confirmation

import (
	"context"
	"errors"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"
)

// A cancelled context prevents os/exec from starting the real program.
// Every live request in this suite uses a local Go substitute.
func TestNativeAlreadyCancelled(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	got, err := Native(ctx, "cancelled before process creation", 1)
	if got != string(Denied) || !errors.Is(err, context.Canceled) {
		t.Fatal(got, err)
	}
}

func TestNativeButtonContract(t *testing.T) {
	const prompt = "--注意\n仓库　/project \"a\"\n确认执行"
	failed := errors.New("process exited unsuccessfully")
	for _, test := range []struct {
		output  string
		failure error
		want    Decision
	}{
		{"确认执行\n", nil, Approved},
		{"确认执行", nil, Approved},
		{"取消\n", nil, Denied},
		{"-128\n", nil, Denied},
		{"", nil, Unavailable},
		{"approved", nil, Unavailable},
		{" 确认执行\n", nil, Unavailable},
		{"确认执行\n取消\n", nil, Unavailable},
		{"确认执行\n", failed, Unavailable},
		{"确认执行\n", context.DeadlineExceeded, Timeout},
	} {
		show := func(ctx context.Context, message string) ([]byte, error) {
			if message != prompt || ctx.Err() != nil {
				t.Fatal(message, ctx.Err())
			}
			return []byte(test.output), test.failure
		}
		got, err := native(t.Context(), prompt, 4, show)
		if got != string(test.want) || !errors.Is(err, test.failure) {
			t.Errorf("%q: got %s %v, want %s %v", test.output, got, err, test.want, test.failure)
		}
	}
}

func TestNativeDeadline(t *testing.T) {
	for _, n := range []int{-1, 0, math.MaxInt} {
		if got, err := native(t.Context(), "", n, nil); got != string(Timeout) || !errors.Is(err, context.DeadlineExceeded) {
			t.Fatal(n, got, err)
		}
	}
	parent, stop := context.WithTimeout(t.Context(), time.Minute)
	defer stop()
	got, err := native(parent, "before click", 120, func(ctx context.Context, message string) ([]byte, error) {
		deadline, _ := ctx.Deadline()
		earlier, _ := parent.Deadline()
		if !deadline.Equal(earlier) {
			t.Fatal("lost earlier caller deadline")
		}
		stop()
		return []byte("确认执行\n"), nil
	})
	if got != string(Denied) || !errors.Is(err, context.Canceled) {
		t.Fatalf("late reply accepted: %s %v", got, err)
	}
}

func TestNativeReapsTimedOutPeer(t *testing.T) {
	dir := t.TempDir()
	source := filepath.Join(dir, "dialog.go")
	peer := filepath.Join(dir, "dialog")
	const program = `package main
import("os";"time")
func main(){os.Stdout.WriteString("确认执行\n");time.Sleep(time.Minute)}
`
	if err := os.WriteFile(source, []byte(program), 0600); err != nil {
		t.Fatal(err)
	}
	build := exec.CommandContext(t.Context(), "go", "build", "-o", peer, source)
	build.Dir = dir
	build.Env = []string{"PATH=" + os.Getenv("PATH"), "HOME=" + dir, "TMPDIR=" + dir, "GOCACHE=" + os.Getenv("GOCACHE"),
		"GOENV=off", "GOWORK=off", "GOPROXY=off", "GOTOOLCHAIN=local", "CGO_ENABLED=0"}
	if out, err := build.CombinedOutput(); err != nil {
		t.Fatalf("build private peer: %v %s", err, out)
	}
	show := func(ctx context.Context, message string) ([]byte, error) {
		cmd := exec.CommandContext(ctx, peer, message)
		cmd.Env = []string{}
		out, err := cmd.Output()
		if cmd.ProcessState == nil || cmd.ProcessState.Success() || string(out) != "确认执行\n" || err == nil {
			t.Fatalf("expected failed peer after a partial response: %v %q", err, out)
		}
		return out, err
	}
	got, err := native(t.Context(), "private timeout test", 1, show)
	if got != string(Timeout) || !errors.Is(err, context.DeadlineExceeded) {
		t.Fatal(got, err)
	}
}
