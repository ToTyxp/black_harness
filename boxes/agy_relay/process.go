package agyrelay

import (
	"bufio"
	"bytes"
	"context"
	"errors"
	"io"
	"math"
	"os"
	"os/exec"
	"syscall"
	"time"

	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/lead"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/contracts/primitives/textbudget"
	"bbx-go/vocab"
)

const (
	exitTimeout     = 5 * time.Second
	diagnosticBytes = 512
)

type diagnostic struct {
	*textbudget.HeadTailBytesBuffer
}

func (d diagnostic) Write(p []byte) (int, error) {
	d.Feed(p)
	return len(p), nil
}

func timeout() error {
	return vocab.NewError("lead", "AGY_FAILED", "AGY did not exit in time.")
}

func (r *AgyRelay) run(repo string, events *stream) (lead.LeadReply, error) {
	line, err := events.request.wire()
	if err != nil {
		return lead.LeadReply{}, err
	}
	cmd := command(repo, events.expected, line)
	wall := modelpolicy.Default().Timeouts["lead_wall_timeout_sec"]
	return r.exchange(cmd, events, time.Duration(wall*float64(time.Second)), exitTimeout)
}

func command(repo, session, line string) *exec.Cmd {
	args := []string{"--agent", lead.RelayAgent, "--output-format", "stream-json"}
	if session != "" {
		args = append(args, "--conversation", session)
	}
	cmd := exec.Command("agy", append(args, "-p", line)...)
	cmd.Dir = repo
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	base := map[string]string{"AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
	for _, k := range []string{"PATH", "HOME", "TMPDIR", "LANG", "LC_ALL"} {
		if v, ok := os.LookupEnv(k); ok {
			base[k] = v
		}
	}
	for name, value := range runtimeenv.CleanGitEnv(base) {
		cmd.Env = append(cmd.Env, name+"="+value)
	}
	return cmd
}

func consumeLines(r io.Reader, deadline time.Time, handle func([]byte) error) error {
	in := bufio.NewReader(r)
	for {
		line, err := in.ReadBytes('\n')
		if !time.Now().Before(deadline) {
			return timeout()
		}
		// An interrupted read can still return buffered bytes. Only EOF
		// may terminate the relay's last event without a trailing newline.
		if err != nil && err != io.EOF {
			return err
		}
		if len(line) > 0 {
			if e := handle(bytes.TrimSuffix(line, []byte{'\n'})); e != nil {
				return e
			}
		}
		if err == io.EOF {
			return nil
		}
	}
}

// Observe the child without reaping it. On Darwin a process that has already
// exited at registration time can yield ESRCH instead of NOTE_EXIT. In both
// cases the caller still owns the child and must collect its actual status.
func observeExit(queue, pid int, limit time.Duration) error {
	event := syscall.Kevent_t{Ident: uint64(pid), Filter: syscall.EVFILT_PROC, Flags: syscall.EV_ADD | syscall.EV_ONESHOT, Fflags: syscall.NOTE_EXIT}
	var result [1]syscall.Kevent_t
	bound := syscall.NsecToTimespec(int64(limit))
	n, err := syscall.Kevent(queue, []syscall.Kevent_t{event}, result[:], &bound)
	if err == nil && n == 0 {
		return timeout()
	}
	if result[0].Flags&syscall.EV_ERROR != 0 {
		err = syscall.Errno(result[0].Data)
	}
	if err == syscall.ESRCH {
		return nil
	}
	return err
}

// No goroutine calls Wait. Keeping the child unreaped until all signals
// have been sent prevents a recycled PID from identifying another group.
func watchExit(pid int, limit time.Duration) <-chan error {
	exited := make(chan error, 1)
	go func() {
		defer close(exited)
		queue, err := syscall.Kqueue()
		if err == nil {
			syscall.CloseOnExec(queue)
			err = observeExit(queue, pid, limit)
			syscall.Close(queue)
		}
		exited <- err
	}()
	return exited
}

// A failed relay may leave descendants even after the group leader exits.
func cancelGroup(signal func(syscall.Signal) error, exited <-chan error, grace time.Duration) error {
	if err := signal(syscall.SIGTERM); err != nil {
		if err == syscall.ESRCH {
			return nil
		}
		return err
	}
	timer := time.NewTimer(grace)
	defer timer.Stop()
	var observed error
	select {
	case observed = <-exited:
		if signal(0) != nil {
			return observed
		}
		<-timer.C
	case <-timer.C:
	}
	err := signal(syscall.SIGKILL)
	if err == syscall.ESRCH {
		return observed
	}
	return errors.Join(observed, err)
}

func (r *AgyRelay) stopOrFinish(err error, exited <-chan error, wait, grace time.Duration, signal func(syscall.Signal) error) error {
	if err == nil {
		select {
		case err = <-exited:
			if err == nil {
				return nil
			}
		case <-r.done:
			err = context.Canceled
		case <-time.After(wait):
			err = timeout()
		}
	}
	stopErr := cancelGroup(signal, exited, grace)
	return errors.Join(err, stopErr, <-exited)
}

func (r *AgyRelay) exchange(cmd *exec.Cmd, events *stream, wall, grace time.Duration) (reply lead.LeadReply, err error) {
	select {
	case <-r.done:
		return reply, context.Canceled
	default:
	}
	start := time.Now()
	deadline := start.Add(wall)
	preview, _ := textbudget.NewHeadTailBytesBuffer(diagnosticBytes)
	cmd.Stderr = diagnostic{preview}
	cmd.WaitDelay = grace
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return reply, err
	}
	defer stdout.Close()
	if err = cmd.Start(); err != nil {
		if errors.Is(err, exec.ErrNotFound) || os.IsNotExist(err) {
			return reply, vocab.NewError("lead", "AGY_UNAVAILABLE", err.Error())
		}
		return reply, err
	}
	err = r.readEvents(stdout, deadline, events)
	wait := max(0, min(grace, time.Until(deadline)))
	// Bound the notification by the initial wait, TERM grace and KILL grace.
	exited := watchExit(cmd.Process.Pid, wait+2*grace)
	err = r.stopOrFinish(err, exited, wait, grace, func(sig syscall.Signal) error { return syscall.Kill(-cmd.Process.Pid, sig) })
	status := cmd.Wait()
	if err != nil {
		return reply, err
	}
	reply, err = events.finish(status, preview.Text())
	reply.DurationMS = int(math.RoundToEven(float64(time.Since(start)) / float64(time.Millisecond)))
	return reply, err
}

// Keep callbacks on the dispatching goroutine. Closing the pipe interrupts
// ReadBytes even if a partial line was the last output. Join the watcher
// before handing pipe ownership back to cmd.Wait.
func (r *AgyRelay) readEvents(stdout io.ReadCloser, deadline time.Time, events *stream) error {
	finished := make(chan struct{})
	stopped := make(chan struct{})
	go func() {
		defer close(stopped)
		select {
		case <-r.done:
		case <-time.After(time.Until(deadline)):
		case <-finished:
			return
		}
		stdout.Close()
	}()
	err := consumeLines(stdout, deadline, events.consume)
	close(finished)
	<-stopped
	if err != nil {
		select {
		case <-r.done:
			return context.Canceled
		default:
		}
	}
	return err
}
