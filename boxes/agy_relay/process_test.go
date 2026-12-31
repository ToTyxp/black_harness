package agyrelay

import (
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
import ("encoding/json"; "os"; "fmt"; "time"; "strings")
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
	ev := stream{request: request{action: "start", tier: "flash", lock: "lock"}, bind: func(id, dest string) error {
		if id != session || dest != recipient {
			t.Fatalf("bad binding: %s,%s", id, dest)
		}
		return nil
	}}
	reply, err := run(dir, &ev)
	if err != nil || reply.ReportJSON != "{}" || reply.Recipient != recipient || reply.DurationMS < 0 {
		t.Fatalf("fake: %+v, %v", reply, err)
	}
	if _, err := run(dir, &stream{request: request{tier: "\xff"}}); err == nil || !strings.Contains(err.Error(), "UTF") {
		t.Fatalf("invalid wire: %v", err)
	}
	cmd := command(dir, "", "stderr")
	_, err = exchange(cmd, &stream{}, 5*time.Second, time.Second)
	preview := domainCode(t, err, "AGY_FAILED").Message
	if len(preview) > diagnosticBytes || !strings.HasPrefix(preview, "头") || !strings.HasSuffix(preview, "尾") || !strings.Contains(preview, "elided") {
		t.Fatalf("stderr: %q", preview)
	}
	for _, mode := range []string{"bad", "unfinished", "eof"} {
		t.Run(mode, func(t *testing.T) {
			cmd := command(dir, "", mode)
			_, err := exchange(cmd, &stream{}, time.Second, 500*time.Millisecond)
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
	if _, err := exchange(cmd, &stream{}, time.Second, time.Second); err == nil {
		t.Fatal("duplicate stdout ignored")
	}
	cmd = command(dir, "", "")
	cmd.Path = dir
	if _, err := exchange(cmd, &stream{}, time.Second, time.Second); err == nil || errors.Is(err, exec.ErrNotFound) {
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
