package apphold

import (
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"syscall"
	"testing"
	"testing/synctest"
	"time"

	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/boxes/codex_runner/stops"
)

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func TestAppHoldContract(t *testing.T) {
	raw, err := os.ReadFile("../../../tests/fixtures/apphold.json")
	must(t, err)
	var f struct {
		Cases []struct {
			Instance string `json:"pool_instance_id"`
			Mode     string
			Held     bool `json:"while_held"`
			Closed   bool `json:"after_close"`
			Record   map[string]any
		}
	}
	must(t, json.Unmarshal(raw, &f))
	if len(f.Cases) == 0 {
		t.Fatal("empty fixture")
	}
	for _, c := range f.Cases {
		config := t.TempDir()
		must(t, os.Chmod(config, 0700))
		if ok, err := Released(config); ok || !os.IsNotExist(err) {
			t.Fatal(ok, err)
		}
		file, err := Hold(config, time.Now())
		must(t, err)
		info, err := file.Stat()
		must(t, err)
		if fmt.Sprintf("%04o", info.Mode()) != c.Mode {
			t.Fatal(info.Mode())
		}
		if ok, err := Released(config); err != nil || ok != c.Held {
			t.Fatal(ok, err)
		}
		must(t, Publish(config, c.Instance, os.Getpid()))
		data, err := stops.ReadPrivate(filepath.Join(config, recordName))
		must(t, err)
		// The reference used the Python caller's own PID in all three roles.
		for _, field := range []string{"pool_pid", "app_pid", "app_pgid"} {
			if c.Record[field] != c.Record["pool_pid"] {
				t.Fatal("unexpected reference ownership")
			}
		}
		for _, field := range []string{"pool_pid", "app_pid", "app_pgid"} {
			c.Record[field] = os.Getpid()
		}
		if !reflect.DeepEqual(data, c.Record) {
			t.Fatal(data, c.Record)
		}
		must(t, file.Close())
		if ok, err := Released(config); err != nil || ok != c.Closed {
			t.Fatal(ok, err)
		}
		if !Reap(config, time.Now(), "other") {
			t.Fatal("stale record should not be inspected when unlocked")
		}
	}
}

// Only the test process inherits this descriptor; no app server is started.
func TestInheritedGroupLock(t *testing.T) {
	if os.Getenv("BBX_TEST_INHERITED_LOCK") == "1" {
		_, err := io.Copy(io.Discard, os.Stdin)
		must(t, err)
		return
	}
	config := t.TempDir()
	must(t, os.Chmod(config, 0700))
	owner, err := Hold(config, time.Now())
	must(t, err)
	defer owner.Close()
	child := exec.Command(os.Args[0], "-test.run=^TestInheritedGroupLock$")
	child.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	child.Env = []string{"BBX_TEST_INHERITED_LOCK=1", "HOME=" + config, "TMPDIR=" + config}
	child.ExtraFiles = []*os.File{owner}
	stdin, err := child.StdinPipe()
	must(t, err)
	defer stdin.Close()
	must(t, child.Start())
	defer func() {
		if child.ProcessState == nil {
			child.Process.Kill()
			child.Wait()
		}
	}()
	must(t, owner.Close())
	must(t, Publish(config, "original", child.Process.Pid))
	if Reap(config, time.Now(), "other") {
		t.Fatal("wrong instance released a live group")
	}
	if ok, err := Released(config); ok || err != nil {
		t.Fatal(ok, err)
	}
	if !Reap(config, time.Now().Add(defaults.ProcessShutdownTimeout), "original") {
		t.Fatal("owned test process not reaped")
	}
	if err := child.Wait(); err == nil || child.ProcessState.Sys().(syscall.WaitStatus).Signal() != syscall.SIGTERM {
		t.Fatalf("unexpected status %v", err)
	}
	if ok, err := Released(config); !ok || err != nil {
		t.Fatal(ok, err)
	}
}

func TestLockErrors(t *testing.T) {
	config := t.TempDir()
	must(t, os.Chmod(config, 0700))
	if _, err := Hold(filepath.Join(config, "missing"), time.Now()); err == nil {
		t.Fatal("missing parent")
	}
	if err := Publish(config, "\xff", 2); err == nil {
		t.Fatal("invalid publication")
	}
	name := filepath.Join(config, lockName)
	must(t, os.WriteFile(name, nil, 0644))
	must(t, os.Chmod(name, 0644))
	if _, err := Hold(config, time.Now()); err == nil {
		t.Fatal("public lock")
	}
	must(t, os.Chmod(name, 0600))
	file, err := Hold(config, time.Now())
	must(t, err)
	defer file.Close()
	if Reap(config, time.Now(), "") {
		t.Fatal("missing record")
	}
	must(t, os.WriteFile(filepath.Join(config, recordName), []byte("{}"), 0600))
	if Reap(config, time.Now(), "") {
		t.Fatal("short record")
	}
	must(t, Publish(config, "bad", 1))
	if Reap(config, time.Now(), "bad") {
		t.Fatal("invalid PID")
	}
}

func TestStaleOwnershipAndBusyLock(t *testing.T) {
	config := t.TempDir()
	must(t, os.Chmod(config, 0700))
	held, err := Hold(config, time.Now())
	must(t, err)
	defer held.Close()
	other, err := os.Open(filepath.Join(config, lockName))
	must(t, err)
	defer other.Close()
	// A dead leader with a lingering inherited lock. Signal 0 only probes existence.
	must(t, Publish(config, "owner", 1<<31-1))
	must(t, signalOwner(config, "owner", other, 0))
	must(t, signalOwner(config, "owner", held, 0))
	// This child shares our process group and cannot be its owner.
	child := exec.Command(os.Args[0], "-test.run=^TestInheritedGroupLock$")
	child.Env = []string{"BBX_TEST_INHERITED_LOCK=1", "HOME=" + config, "TMPDIR=" + config}
	stdin, err := child.StdinPipe()
	must(t, err)
	defer stdin.Close()
	must(t, child.Start())
	defer func() { stdin.Close(); child.Wait() }()
	must(t, Publish(config, "owner", child.Process.Pid))
	if err = claim(config, "owner", other, time.Now()); err == nil || err.Error() != "App-server still holds its lock" {
		t.Fatal(err)
	}
	// The contender must observe a held lock on its first probe. Wait until
	// it is durably sleeping before unlocking, independent of child exit timing.
	synctest.Test(t, func(t *testing.T) {
		start := time.Now()
		result := make(chan error, 1)
		go func() { result <- claim(config, "owner", other, start.Add(defaults.ProcessShutdownTimeout)) }()
		synctest.Wait()
		if len(result) != 0 {
			t.Fatal("competing descriptor claimed a held lock")
		}
		must(t, held.Close())
		must(t, <-result)
		if elapsed := time.Since(start); elapsed != defaults.PoolLockPoll {
			t.Fatalf("expected exactly one lock poll, got %v", elapsed)
		}
	})
	must(t, finalClaim(other))
}
