package agyrelay

import (
	"bufio"
	"bytes"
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

func run(repo string, events *stream) (lead.LeadReply, error) {
	line, err := events.request.wire()
	if err != nil {
		return lead.LeadReply{}, err
	}
	cmd := command(repo, events.expected, line)
	wall := modelpolicy.Default().Timeouts["lead_wall_timeout_sec"]
	return exchange(cmd, events, time.Duration(wall*float64(time.Second)), exitTimeout)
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
		if len(line) > 0 {
			if e := handle(bytes.TrimSuffix(line, []byte{'\n'})); e != nil {
				return e
			}
		}
		if err == io.EOF {
			return nil
		}
		if err != nil {
			return err
		}
	}
}

// A failed relay may leave descendants even after the group leader exits.
func cancelGroup(signal func(syscall.Signal) error, done <-chan error, grace time.Duration) {
	if signal(syscall.SIGTERM) == nil {
		timer := time.NewTimer(grace)
		defer timer.Stop()
		select {
		case <-done:
			if signal(0) != nil {
				return
			}
			<-timer.C
		case <-timer.C:
		}
		signal(syscall.SIGKILL)
	}
	select {
	case <-done:
	case <-time.After(grace):
	}
}

func exchange(cmd *exec.Cmd, events *stream, wall, grace time.Duration) (reply lead.LeadReply, err error) {
	start := time.Now()
	deadline := start.Add(wall)
	preview, _ := textbudget.NewHeadTailBytesBuffer(diagnosticBytes)
	cmd.Stderr = diagnostic{preview}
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
	// Closing an unfinished line unblocks ReadBytes even when the relay stalls.
	timer := time.AfterFunc(time.Until(deadline), func() { stdout.Close() })
	err = consumeLines(stdout, deadline, events.consume)
	timer.Stop()
	done := make(chan error, 1)
	go func() {
		done <- cmd.Wait()
		close(done)
	}()
	defer func() {
		if err != nil {
			cancelGroup(func(sig syscall.Signal) error { return syscall.Kill(-cmd.Process.Pid, sig) }, done, grace)
		}
	}()
	if err != nil {
		return reply, err
	}
	select {
	case status := <-done:
		reply, err = events.finish(status, preview.Text())
		reply.DurationMS = int(math.RoundToEven(float64(time.Since(start)) / float64(time.Millisecond)))
		return reply, err
	case <-time.After(min(grace, time.Until(deadline))):
		return reply, timeout()
	}
}
