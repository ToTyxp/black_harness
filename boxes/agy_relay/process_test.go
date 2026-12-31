package agyrelay

import (
	"context"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"testing"
	"time"
)

// The fake is a local Go process. It has no model client and never reads a
// credential. The exchange runs with its directory as the entire search path.
func fakeRelay(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	src := filepath.Join(dir, "fake.go")
	writeFile(t, src, `package main
import ("encoding/json"; "os"; "fmt"; "time"; "strings"; "os/signal"; "syscall")
func main() {
	if os.Getenv("AGY_CLI_DISABLE_AUTO_UPDATE")!="true" || os.Getenv("GIT_DIR")!="" || strings.Join(os.Args[1:5]," ")!="--agent bbx-relay --output-format stream-json" {
		panic("wrong environment or flags")
	}
	switch raw:=os.Args[len(os.Args)-1];raw {
	case "stderr":
		fmt.Fprintln(os.Stderr,"头"+strings.Repeat("中",50000)+"尾")
		os.Exit(2)
	case "bad":
		fmt.Println("{")
		time.Sleep(time.Minute)
	case "unfinished":
		fmt.Print("{")
		time.Sleep(time.Minute)
	case "eof":
		os.Stdout.Close()
		time.Sleep(time.Minute)
	case "cancel-line", "cancel-eof", "ignore-term":
		if raw=="ignore-term"{signal.Ignore(syscall.SIGTERM)}
		if raw=="cancel-line" {fmt.Print("{")} else {os.Stdout.Close()}
		ready:=os.NewFile(3,"ready")
		if _,err:=ready.Write([]byte{1});err!=nil{panic(err)}
		ready.Close()
		time.Sleep(time.Minute)
	default:
		var request map[string]string
		if json.Unmarshal([]byte(raw),&request)!=nil || request["bbx_relay"]!="start" || request["lock"]!="lock" {panic("wrong request")}
		fmt.Println(`+"\x60"+initLine+"\x60"+`)
		fmt.Println(`+"\x60"+contactLine+"\x60"+`)
		fmt.Print(`+"\x60"+resultLine+"\x60"+`)
	}
}
`)
	build := exec.Command("go", "build", "-o", filepath.Join(dir, "agy"), src)
	build.Env = []string{"GOENV=off", "GOTOOLCHAIN=local", "GOPROXY=off", "GOWORK=off", "CGO_ENABLED=0"}
	for _, k := range []string{"PATH", "HOME", "TMPDIR", "GOCACHE", "GOMODCACHE"} {
		build.Env = append(build.Env, k+"="+os.Getenv(k))
	}
	if out, err := build.CombinedOutput(); err != nil {
		t.Fatalf("build fake: %v %s", err, out)
	}
	t.Setenv("PATH", dir)
	t.Setenv("GIT_DIR", "invalid")
	return dir
}

func TestRelayProcess(t *testing.T) {
	dir := fakeRelay(t)
	relay := New(dir)
	ev := stream{request: request{action: "start", tier: "flash", lock: "lock"}, bind: func(id, dest string) error {
		if id != session || dest != recipient {
			t.Fatalf("bad binding: %s,%s", id, dest)
		}
		return nil
	}}
	reply, err := relay.run(dir, &ev)
	if err != nil || reply.ReportJSON != "{}" || reply.Recipient != recipient || reply.DurationMS < 0 {
		t.Fatalf("fake: %+v, %v", reply, err)
	}
	if _, err := relay.run(dir, &stream{request: request{tier: "\xff"}}); err == nil || !strings.Contains(err.Error(), "UTF") {
		t.Fatalf("invalid wire: %v", err)
	}
	cmd := command(dir, "", "stderr")
	_, err = relay.exchange(cmd, &stream{}, 5*time.Second, time.Second)
	preview := domainCode(t, err, "AGY_FAILED").Message
	if len(preview) > diagnosticBytes || !strings.HasPrefix(preview, "头") || !strings.HasSuffix(preview, "尾") || !strings.Contains(preview, "elided") {
		t.Fatalf("stderr: %q", preview)
	}
	for _, mode := range []string{"bad", "unfinished", "eof"} {
		t.Run(mode, func(t *testing.T) {
			cmd := command(dir, "", mode)
			_, err := relay.exchange(cmd, &stream{}, time.Second, 500*time.Millisecond)
			if err == nil || cmd.ProcessState == nil || cmd.ProcessState.Success() {
				t.Fatalf("not reaped: %v, %v", cmd.ProcessState, err)
			}
			if mode != "bad" && domainCode(t, err, "AGY_FAILED").Message != "AGY did not exit in time." {
				t.Fatalf("timeout: %v", err)
			}
		})
	}
	cmd = command(dir, "", "")
	cmd.Stdout = io.Discard
	if _, err := relay.exchange(cmd, &stream{}, time.Second, time.Second); err == nil {
		t.Fatal("duplicate stdout ignored")
	}
	cmd = command(dir, "", "")
	cmd.Path = dir
	if _, err := relay.exchange(cmd, &stream{}, time.Second, time.Second); err == nil || errors.Is(err, exec.ErrNotFound) {
		t.Fatalf("launch: %v", err)
	}
}

func TestReadErrorsAndCancellation(t *testing.T) {
	r, err := os.Open(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close()
	if err := consumeLines(r, time.Now().Add(time.Second), new(stream).consume); err == nil {
		t.Fatal("read error ignored")
	}
	if err := consumeLines(strings.NewReader("x\ny\n"), time.Now().Add(-time.Second), new(stream).consume); domainCode(t, err, "AGY_FAILED").Message == "" {
		t.Fatal("missing diagnostic")
	}
	for _, tc := range []struct {
		exited, alive bool
		want          []syscall.Signal
	}{
		{true, false, []syscall.Signal{syscall.SIGTERM, 0}},
		{true, true, []syscall.Signal{syscall.SIGTERM, 0, syscall.SIGKILL}},
		{false, true, []syscall.Signal{syscall.SIGTERM, syscall.SIGKILL}},
	} {
		done := make(chan error)
		if tc.exited {
			close(done)
		}
		var got []syscall.Signal
		cancelGroup(func(sig syscall.Signal) error {
			got = append(got, sig)
			if sig == 0 && !tc.alive {
				return syscall.ESRCH
			}
			if sig == syscall.SIGKILL && !tc.exited {
				close(done)
			}
			return nil
		}, done, 10*time.Millisecond)
		if !slices.Equal(got, tc.want) {
			t.Errorf("signals: %v want %v", got, tc.want)
		}
	}
}

func TestRelayCancellationReapsProcessGroup(t *testing.T) {
	dir := fakeRelay(t)
	stopped := make(chan struct{})
	close(stopped)
	unstarted := command(dir, "", "unfinished")
	_, err := NewWithDone(dir, stopped).exchange(unstarted, &stream{}, exitTimeout, exitTimeout)
	if !errors.Is(err, context.Canceled) || unstarted.Process != nil {
		t.Fatalf("pre-cancelled relay started: %v, %v", unstarted.Process, err)
	}
	for _, mode := range []string{"cancel-line", "cancel-eof", "ignore-term"} {
		t.Run(mode, func(t *testing.T) {
			ready, notify, err := os.Pipe()
			if err != nil {
				t.Fatal(err)
			}
			defer ready.Close()
			defer notify.Close()
			if err = ready.SetReadDeadline(time.Now().Add(exitTimeout)); err != nil {
				t.Fatal(err)
			}
			cancel := make(chan struct{})
			relay := NewWithDone(dir, cancel)
			cmd := command(dir, "", mode)
			cmd.ExtraFiles = []*os.File{notify}
			result := make(chan error, 1)
			go func() {
				_, err := relay.exchange(cmd, &stream{}, 2*exitTimeout, 500*time.Millisecond)
				result <- err
			}()
			var marker [1]byte
			_, readErr := io.ReadFull(ready, marker[:])
			close(cancel)
			err = <-result
			if readErr != nil || marker[0] != 1 || !errors.Is(err, context.Canceled) {
				t.Fatalf("peer handshake: %v, cancellation: %v", readErr, err)
			}
			if cmd.ProcessState == nil || cmd.ProcessState.Success() || syscall.Kill(-cmd.Process.Pid, 0) != syscall.ESRCH {
				t.Fatal("interrupted relay still running or not reaped")
			}
			if mode == "ignore-term" && cmd.ProcessState.Sys().(syscall.WaitStatus).Signal() != syscall.SIGKILL {
				t.Fatal("term-resistant peer escaped escalation")
			}
		})
	}
}

// The second registration observes a child already known to be dead. Both
// observations leave ownership with the single Wait below, even on exit 2.
func TestExitBeforeRegistration(t *testing.T) {
	dir := fakeRelay(t)
	cmd := command(dir, "", "stderr")
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	if err := <-watchExit(cmd.Process.Pid, exitTimeout); err != nil {
		cmd.Wait()
		t.Fatal(err)
	}
	exit := watchExit(cmd.Process.Pid, exitTimeout)
	var sent []syscall.Signal
	err := New(dir).stopOrFinish(nil, exit, exitTimeout, exitTimeout, func(s syscall.Signal) error {
		sent = append(sent, s)
		return syscall.ESRCH
	})
	status := cmd.Wait()
	if err != nil || status == nil || cmd.ProcessState.ExitCode() != 2 || len(sent) != 0 {
		t.Fatalf("already exited: observer=%v status=%v signals=%v", err, status, sent)
	}
	if _, err := new(stream).finish(status, "exited"); err == nil {
		t.Fatal("lost failed status")
	}
}

func TestObservationTimeoutIsNotAnExit(t *testing.T) {
	dir := fakeRelay(t)
	cmd := command(dir, "", "unfinished")
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	pid := cmd.Process.Pid
	expired := <-watchExit(pid, 0)
	// Reap only the local child, before checking assertions.
	exited := watchExit(pid, exitTimeout)
	stopErr := cancelGroup(func(s syscall.Signal) error { return syscall.Kill(-pid, s) }, exited, time.Second)
	observed := <-exited
	status := cmd.Wait()
	if expired == nil || stopErr != nil || observed != nil || status == nil || cmd.ProcessState.Success() {
		t.Fatalf("observation=%v stop=%v exit=%v wait=%v", expired, stopErr, observed, status)
	}
}

func TestGroupSignalErrors(t *testing.T) {
	for _, tc := range []struct{ term, kill, want error }{
		{syscall.ESRCH, nil, nil}, {syscall.EPERM, nil, syscall.EPERM}, {nil, syscall.ESRCH, nil}, {nil, syscall.EPERM, syscall.EPERM},
	} {
		got := cancelGroup(func(s syscall.Signal) error {
			if s == syscall.SIGTERM {
				return tc.term
			}
			return tc.kill
		}, nil, 0)
		if !errors.Is(got, tc.want) {
			t.Fatalf("signal failure %v, want %v", got, tc.want)
		}
	}
}
