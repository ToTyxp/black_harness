package appserver

import (
	"context"
	"errors"
	"io"
	"log"
	"os"
	"os/exec"
	"path/filepath"
	"syscall"
	"time"

	"bbx-go/boxes/codex_runner/apphold"
	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/boxes/codex_runner/diagnostics"
	"bbx-go/boxes/codex_runner/home"
)

type childProcess struct {
	cmd            *exec.Cmd
	stdin          io.WriteCloser
	stdout, stderr io.ReadCloser
	exited         chan struct{}
}

func (a *AppServer) PID() int {
	if a.process == nil {
		return 0
	}
	return a.process.cmd.Process.Pid
}

// WaitExited observes the process independently of the durable stop evidence.
func (a *AppServer) WaitExited(ctx context.Context) bool {
	if a.process == nil {
		return true
	}
	select {
	case <-a.process.exited:
		return true
	case <-ctx.Done():
		return false
	}
}

func startChild(cmd *exec.Cmd) (*childProcess, error) {
	in, e1 := cmd.StdinPipe()
	out, e2 := cmd.StdoutPipe()
	stderr, e3 := cmd.StderrPipe()
	if err := errors.Join(e1, e2, e3); err != nil {
		for _, file := range []io.Closer{in, out, stderr} {
			if file != nil {
				file.Close()
			}
		}
		return nil, err
	}
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	return &childProcess{cmd, in, out, stderr, make(chan struct{})}, nil
}

func (a *AppServer) launch(binary, dir string, proxy map[string]string) (*childProcess, error) {
	lock, err := apphold.Hold(a.config, time.Now().Add(2*defaults.ProcessShutdownTimeout))
	if err != nil {
		return nil, err
	}
	defer lock.Close()
	if err := os.Remove(filepath.Join(a.config, "app-server.json")); err != nil && !os.IsNotExist(err) {
		return nil, err
	}
	cmd := exec.Command(binary, "--no-daemon", "app-server", "--stdio")
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	cmd.ExtraFiles = []*os.File{lock}
	cmd.Dir = dir
	cmd.Env = []string{}
	for key, value := range home.ChildEnvironment(dir, proxy) {
		cmd.Env = append(cmd.Env, key+"="+value)
	}
	return startChild(cmd)
}

func (a *AppServer) Start(ctx context.Context, binary, dir string, proxy map[string]string) error {
	child, err := a.launch(binary, dir, proxy)
	if err != nil {
		return err
	}
	return a.initialize(ctx, child)
}

func (a *AppServer) initialize(ctx context.Context, child *childProcess) error {
	a.process = child
	go a.waitChild(child)
	if err := apphold.Publish(a.config, a.instance, a.PID()); err != nil {
		// An unpublished child has no durable owner record for Reap. It is
		// still our own process and may ignore EOF before the handshake.
		killErr := child.cmd.Process.Kill()
		child.stdin.Close()
		child.stdout.Close()
		child.stderr.Close()
		close(a.done)
		<-child.exited
		return errors.Join(err, killErr)
	}
	a.attach(child.stdin, child.stdout)
	initCtx, cancel := context.WithTimeout(ctx, defaults.AppRPCTimeout)
	defer cancel()
	_, err := a.Call(initCtx, "initialize", Message{
		"clientInfo":   Message{"name": "bbx-runner", "version": "10.0.0"},
		"capabilities": Message{"experimentalApi": true},
	})
	if err != nil {
		return err
	}
	return a.Send(Message{"method": "initialized"})
}

func (a *AppServer) waitChild(child *childProcess) {
	if err := diagnostics.DrainStderr(child.stderr, filepath.Join(a.config, "app-server.stderr.log")); err != nil {
		log.Printf("Cannot write app-server diagnostics: %v", err)
	}
	// Wait closes all three pipes, so it follows both readers.
	<-a.Done()
	child.cmd.Wait()
	close(child.exited)
}

func (a *AppServer) Close(ctx context.Context) bool {
	if a.process == nil {
		return true
	}
	if !apphold.Reap(a.config, time.Now().Add(2*defaults.ProcessShutdownTimeout), a.instance) {
		return false
	}
	wait, cancel := context.WithTimeout(ctx, defaults.ProcessShutdownTimeout)
	defer cancel()
	return a.WaitExited(wait)
}
