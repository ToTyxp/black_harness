package mcp

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"os/exec"
	"strings"
	"syscall"
	"time"
	"unicode/utf8"

	"bbx-go/assembly/egress"
	"bbx-go/contracts/cli/receipt"
	"bbx-go/contracts/primitives/textbudget"
)

// A receipt is accepted whole or rejected, never parsed as a truncated prefix.
type captureOutput struct {
	body     bytes.Buffer
	stop     context.CancelFunc
	exceeded bool
}

func (o *captureOutput) Write(data []byte) (int, error) {
	if o.body.Len()+len(data) > receipt.MCPOutputLimitBytes {
		o.exceeded = true
		o.stop()
		return len(data), nil
	}
	return o.body.Write(data)
}

type captureDiagnostic struct {
	*textbudget.HeadTailBytesBuffer
}

func (d captureDiagnostic) Write(data []byte) (int, error) {
	d.Feed(data)
	return len(data), nil
}

type outputLimitError struct{}

func (outputLimitError) Error() string { return "MCP_OUTPUT_LIMIT_EXCEEDED" }

// Child and descendants share a new process group. A reaped group leader
// alone is not evidence that every descendant has closed its pipes.
func stopGroup(pid int, done <-chan struct{}, grace time.Duration) {
	_ = syscall.Kill(-pid, syscall.SIGTERM)
	timer := time.NewTimer(grace)
	defer timer.Stop()
	select {
	case <-done:
		if syscall.Kill(-pid, 0) == syscall.ESRCH {
			return
		}
		<-timer.C
	case <-timer.C:
	}
	_ = syscall.Kill(-pid, syscall.SIGKILL)
	<-done
}

func (b *bridge) cancellation(err error) error {
	if errors.Is(err, context.DeadlineExceeded) {
		return fmt.Errorf("BBX tool call timed out after %d seconds", b.timeout.CallSec)
	}
	return errors.New("BBX tool call cancelled")
}

func (b *bridge) capture(ctx context.Context, target string, argv []string, payload *string) (int, string, error) {
	if err := ctx.Err(); err != nil {
		return 0, "", b.cancellation(err)
	}
	run, stop := context.WithCancel(ctx)
	defer stop()
	cmd := exec.Command(target, argv...)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	cmd.Env = append(b.environment(), "BBX_OUTPUT_PROFILE=mcp")
	if payload != nil {
		cmd.Stdin = strings.NewReader(*payload)
	}
	stdout := &captureOutput{stop: stop}
	diag, _ := textbudget.NewHeadTailBytesBuffer(receipt.MCPOutputLimitBytes)
	cmd.Stdout, cmd.Stderr = stdout, captureDiagnostic{diag}
	if err := cmd.Start(); err != nil {
		return 0, "", err
	}
	done := make(chan struct{})
	var waitErr error
	go func() {
		waitErr = cmd.Wait()
		close(done)
	}()
	select {
	case <-done:
	case <-run.Done():
		stopGroup(cmd.Process.Pid, done, time.Duration(b.timeout.ChildTermGraceSec*float64(time.Second)))
	}
	if stdout.exceeded {
		return 0, "", outputLimitError{}
	}
	if err := ctx.Err(); err != nil {
		return 0, "", b.cancellation(err)
	}
	if diag.Size() > 0 {
		b.diagnosticWrites.Lock()
		err := egress.EmitDiagStderr(b.diagnostics, diag.Text(), false)
		b.diagnosticWrites.Unlock()
		if err != nil {
			return 0, "", err
		}
	}
	code := cmd.ProcessState.ExitCode()
	if status := cmd.ProcessState.Sys().(syscall.WaitStatus); status.Signaled() {
		code = -int(status.Signal())
	}
	if !utf8.Valid(stdout.body.Bytes()) {
		return code, "", pipeError(waitErr)
	}
	return code, stdout.body.String(), pipeError(waitErr)
}

// A nonzero CLI exit is part of the receipt. Other Wait failures invalidate it.
func pipeError(err error) error {
	var exit *exec.ExitError
	if errors.As(err, &exit) {
		return nil
	}
	return err
}
