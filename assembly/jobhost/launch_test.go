package jobhost

import (
	"encoding/json"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"syscall"
	"testing"
	"time"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

type scenario struct {
	Receipt                    worktree.SubmitResult
	Wire                       map[string]any
	Warning                    *string
	Launched, Handoffs, Writes int
}
type fixture struct {
	Cases               []scenario
	Authorization, Repo string
	ArgvReceipt         map[string]any
}

func frozen(t *testing.T) fixture {
	t.Helper()
	data, err := os.ReadFile("../../tests/fixtures/jobhost.json")
	if err != nil {
		t.Fatal(err)
	}
	var f fixture
	if err := json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	return f
}

type camp struct {
	worktree.WorktreeOccPort
	start func(string, worktree.SubmitResult, *int, *string) error
	run   func(string, worktree.SubmitResult) error
}

func (c camp) HandoffCamp(repo string, r worktree.SubmitResult, pid *int, failure *string) error {
	return c.start(repo, r, pid, failure)
}

func (c camp) RunCamp(repo string, r worktree.SubmitResult) error {
	return c.run(repo, r)
}

func tempRuntime(t *testing.T) Runtime {
	t.Helper()
	root := t.TempDir()
	return Runtime{
		ConfigDir: filepath.Join(root, "config"), LogDir: filepath.Join(root, "logs"), SnapshotRoot: root,
		OpenWriter: func(string, string) (*os.File, error) { return nil, nil },
		Env:        map[string]string{"HOME": root, "TMPDIR": root, "BBX_LOG_DIR": "must be replaced"},
	}
}

func compileHost(t *testing.T, root string) {
	t.Helper()
	path := filepath.Join(root, "fixture.go")
	body := `package main
import("os";"io";"encoding/json";"syscall")
func main(){
 data,err:=io.ReadAll(os.Stdin)
 if err!=nil {panic(err)}
 var fd syscall.Stat_t
 held:=syscall.Fstat(3,&fd)==nil && fd.Mode&syscall.S_IFMT==syscall.S_IFREG
 record:=map[string]any{"frame":string(data),"args":os.Args[1:],"pid":os.Getpid(),"group":syscall.Getpgrp(),"config":os.Getenv("BBX_CONFIG_DIR"),"logs":os.Getenv("BBX_LOG_DIR"),"held":held}
 b,err:=json.Marshal(record)
 if err!=nil {panic(err)}
 path:=os.Getenv("HOME")+"/observed"
 if err:=os.WriteFile(path+".new",b,0600);err!=nil{panic(err)}
 if err:=os.Rename(path+".new",path);err!=nil{panic(err)}
}
`
	if err := os.WriteFile(path, []byte(body), 0600); err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command("go", "build", "-o", filepath.Join(root, "bin", "bbx-job-host"), path)
	cmd.Dir = root
	cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "HOME=" + root, "TMPDIR=" + root, "GOENV=off", "GOWORK=off", "GOTOOLCHAIN=local", "GOPROXY=off", "CGO_ENABLED=0", "GOCACHE=" + os.Getenv("GOCACHE")}
	if b, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("build job host fixture: %v %s", err, b)
	}
}

type observation struct {
	Frame, Config, Logs string
	Args                []string
	PID, Group          int
	Held                bool
}

func observed(t *testing.T, root string) observation {
	t.Helper()
	path := filepath.Join(root, "observed")
	deadline := time.Now().Add(5 * time.Second)
	var sent observation
	for time.Now().Before(deadline) {
		b, err := os.ReadFile(path)
		if os.IsNotExist(err) {
			time.Sleep(10 * time.Millisecond)
			continue
		}
		if err != nil {
			t.Fatal(err)
		}
		if err := os.Remove(path); err != nil {
			t.Fatal(err)
		}
		if err := json.Unmarshal(b, &sent); err != nil {
			t.Fatal(err)
		}
		return sent
	}
	t.Fatal("no observed handoff")
	return sent
}

func TestJobHostContract(t *testing.T) {
	f := frozen(t)
	rt := tempRuntime(t)
	compileHost(t, rt.SnapshotRoot)
	for _, c := range f.Cases {
		launches, handoffs, pid := 0, 0, 0
		rt.OpenWriter = func(config, snapshot string) (*os.File, error) {
			launches++
			if config != rt.ConfigDir || snapshot != rt.SnapshotRoot {
				t.Fatalf("wrong lock context %s %s", config, snapshot)
			}
			return os.Create(filepath.Join(snapshot, "lock"))
		}
		rt.OCC = camp{start: func(repo string, result worktree.SubmitResult, id *int, failure *string) error {
			handoffs++
			if repo != f.Repo || !reflect.DeepEqual(result, c.Receipt) || id == nil || failure != nil {
				t.Fatalf("handoff: %s %#v %v %v", repo, result, id, failure)
			}
			pid = *id
			return nil
		}}
		warning, err := LaunchJobs(rt, f.Repo, c.Receipt)
		if err != nil || c.Warning != nil || warning != "" || handoffs != c.Handoffs || launches != c.Launched {
			t.Fatalf("launch %d handoffs %d warning %q error %v", launches, handoffs, warning, err)
		}
		if c.Launched == 0 {
			continue
		}
		sent := observed(t, rt.SnapshotRoot)
		if sent.Frame != strings.Repeat(f.Authorization, c.Writes) || sent.PID != pid || sent.PID != sent.Group || !sent.Held || sent.Config != rt.ConfigDir || sent.Logs != rt.LogDir {
			t.Fatalf("handoff observation: %+v", sent)
		}
		if len(sent.Args) != 3 || sent.Args[0] != "--" || sent.Args[1] != f.Repo {
			t.Fatalf("host argv: %v", sent.Args)
		}
		var value map[string]any
		if err := json.Unmarshal([]byte(sent.Args[2]), &value); err != nil || !reflect.DeepEqual(value, c.Wire) || !reflect.DeepEqual(value, f.ArgvReceipt) {
			t.Fatalf("IPC: %v %v", value, err)
		}
	}
}

func TestLaunchFailure(t *testing.T) {
	f := frozen(t)
	result := f.Cases[1].Receipt
	rt := tempRuntime(t)
	failures := 0
	rt.OCC = camp{start: func(repo string, r worktree.SubmitResult, pid *int, reason *string) error {
		if reason != nil && *reason == startFailure && pid == nil {
			failures++
			return nil
		}
		return errors.New("stale handoff")
	}}
	for _, withHost := range []bool{false, true} {
		if withHost {
			compileHost(t, rt.SnapshotRoot)
		}
		_, err := LaunchJobs(rt, f.Repo, result)
		var failure *vocab.BbxError
		if !errors.As(err, &failure) || failure.Code != startFailure || !reflect.DeepEqual(failure.Details["tickets"], result.Tickets) {
			t.Fatalf("missing WAL tickets: %v", err)
		}
		if withHost && observed(t, rt.SnapshotRoot).Frame != "" {
			t.Fatal("failed handoff still authorized the host")
		}
	}
	if failures != 2 {
		t.Fatalf("notified %d failures", failures)
	}
	rt.OCC = camp{start: func(string, worktree.SubmitResult, *int, *string) error { return io.ErrClosedPipe }}
	if err := launchFailure(rt, f.Repo, result, os.ErrNotExist); err != io.ErrClosedPipe {
		t.Fatal(err)
	}
	rt.OpenWriter = func(string, string) (*os.File, error) { return nil, os.ErrPermission }
	if _, err := LaunchJobs(rt, f.Repo, result); err != os.ErrPermission {
		t.Fatal(err)
	}
	result.Tickets = append(result.Tickets, result.Tickets[0])
	if _, err := LaunchJobs(rt, f.Repo, result); err == nil || err == os.ErrPermission {
		t.Fatal("invalid batch reached lock")
	}
	cmd := rt.command(f.Repo, "{}", nil, nil)
	cmd.Stdin = strings.NewReader("")
	if err := start(cmd, nil); err == nil {
		t.Fatal("already assigned stdin")
	}
}

func TestDiagnosticLog(t *testing.T) {
	root := t.TempDir()
	path := filepath.Join(root, diagnosticLog)
	if err := os.WriteFile(path, make([]byte, rotateBytes), 0600); err != nil {
		t.Fatal(err)
	}
	stream, warning := openDiagnostic(root)
	if stream == nil || warning != "" {
		t.Fatal(warning)
	}
	stream.Close()
	if info, err := os.Stat(path + ".1"); err != nil || info.Size() != rotateBytes {
		t.Fatal(info, err)
	}
	if info, err := os.Stat(path); err != nil || info.Mode().Perm()&0077 != 0 {
		t.Fatal(info, err)
	}
	requireWarning := func(dir string) {
		t.Helper()
		if file, warning := openDiagnostic(dir); file != nil || warning != diagWarning {
			t.Fatalf("diagnostic=%v %s", file, warning)
		}
	}
	requireWarning(path)
	if err := os.Remove(path + ".1"); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(path+".1", 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.Truncate(path, rotateBytes); err != nil {
		t.Fatal(err)
	}
	requireWarning(root)
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if err := syscall.Mkfifo(path, 0600); err != nil {
		t.Fatal(err)
	}
	requireWarning(root)
	reader, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NONBLOCK, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer reader.Close()
	requireWarning(root)
}
