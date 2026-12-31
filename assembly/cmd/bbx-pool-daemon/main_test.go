package main

import (
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"

	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/boxes/codex_runner/transport"
)

func copyLock(t *testing.T) *os.File {
	t.Helper()
	lock, err := os.CreateTemp(t.TempDir(), "lock")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { lock.Close() })
	if err = syscall.Flock(int(lock.Fd()), syscall.LOCK_EX); err != nil {
		t.Fatal(err)
	}
	return lock
}

func TestDaemonEntry(t *testing.T) {
	raw, err := os.ReadFile("../../../tests/fixtures/daemonentry.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Input, Stderr string
			Exit          int
		}
	}
	if err = json.Unmarshal(raw, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	for _, tc := range f.Cases {
		dir := t.TempDir()
		lock := copyLock(t)
		fd, err := syscall.Dup(int(lock.Fd()))
		if err != nil {
			t.Fatal(err)
		}
		path := filepath.Join(dir, "diagnostics")
		output, err := os.Create(path)
		if err != nil {
			t.Fatal(err)
		}
		status := 0
		execute([]string{dir, "absent", "snapshot", strconv.Itoa(fd)}, strings.NewReader(tc.Input), output, func(code int) { status = code })
		if err = output.Close(); err != nil {
			t.Fatal(err)
		}
		data, err := os.ReadFile(path)
		if err != nil || status != tc.Exit || string(data) != tc.Stderr {
			t.Fatal(err, status, string(data))
		}
		if err := syscall.Fstat(fd, &syscall.Stat_t{}); err != syscall.EBADF {
			t.Fatal("lock descriptor leaked", err)
		}
	}
	for _, args := range [][]string{nil, {"cfg", "absent", "root", "1"}} {
		if err := launch(args, strings.NewReader(""), os.Stderr); err == nil {
			t.Fatal("accepted", args)
		}
	}
}

func TestMainLifetime(t *testing.T) {
	dir := t.TempDir()
	peer := filepath.Join(dir, "peer")
	source := peer + ".go"
	const program = `package main
import("encoding/json";"os")
func main(){
 dec,enc:=json.NewDecoder(os.Stdin),json.NewEncoder(os.Stdout)
 for{
  var raw map[string]any
  if dec.Decode(&raw)!=nil{return}
  if id:=raw["id"];id!=nil{enc.Encode(map[string]any{"id":id,"result":map[string]any{"data":[]any{}}})}
 }
}`
	if err := os.WriteFile(source, []byte(program), 0600); err != nil {
		t.Fatal(err)
	}
	cmd := exec.CommandContext(t.Context(), "go", "build", "-o", peer, source)
	cmd.Env = []string{"CGO_ENABLED=0", "GOTOOLCHAIN=local", "GOWORK=off", "GOENV=off", "GOPROXY=off", "GOFLAGS=-mod=readonly -buildvcs=false"}
	for _, k := range []string{"HOME", "PATH", "TMPDIR", "GOCACHE", "GOMODCACHE", "GOPATH"} {
		cmd.Env = append(cmd.Env, k+"="+os.Getenv(k))
	}
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatal(err, string(out))
	}
	t.Chdir(dir)
	t.Setenv("HOME", dir)
	t.Setenv("CODEX_HOME", filepath.Join(dir, "profile"))
	lock := copyLock(t)
	fd, err := syscall.Dup(int(lock.Fd()))
	if err != nil {
		t.Fatal(err)
	}
	input, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer input.Close()
	if _, err = w.WriteString("{\"proxy\":{},\"denied_paths\":[]}\n"); err != nil {
		t.Fatal(err)
	}
	w.Close()
	argv, stdin := os.Args, os.Stdin
	defer func() { os.Args, os.Stdin = argv, stdin }()
	os.Args = []string{"bbx-pool-daemon", "cfg", peer, "root", strconv.Itoa(fd)}
	os.Stdin = input
	done := make(chan struct{})
	go func() { main(); close(done) }()
	deadline := time.Now().Add(defaults.AppRPCTimeout)
	for {
		if _, err = protocol.ReadState("cfg"); err == nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("no control state", err)
		}
		time.Sleep(defaults.PoolLockPoll)
	}
	result := transport.Control(transport.UnixPoolTransport{}, "cfg", "stop", defaults.PoolRequestTimeout)
	if result["stopping"] != true {
		t.Fatal(result)
	}
	select {
	case <-done:
	case <-time.After(defaults.AppRPCTimeout):
		t.Fatal("daemon did not stop")
	}
	if _, err := os.Stat(filepath.Join("cfg", protocol.State)); !os.IsNotExist(err) {
		t.Fatal("leftover state", err)
	}
}

func TestConcurrentNotices(t *testing.T) {
	var sink strings.Builder
	writer := &daemonLog{sink: &sink}
	complete := make(chan error, 2)
	for _, notice := range []string{"observer\n", "startup\n"} {
		go func() { _, err := writer.Write([]byte(notice)); complete <- err }()
	}
	for range 2 {
		if err := <-complete; err != nil {
			t.Fatal(err)
		}
	}
	if got := sink.String(); got != "observer\nstartup\n" && got != "startup\nobserver\n" {
		t.Fatal(got)
	}
}
