package worktree_occ

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"bbx-go/contracts/policies/reviewpolicy"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func gateConfig(slots int) reviewpolicy.GateExecutionPolicy {
	return reviewpolicy.GateExecutionPolicy{IdleTimeoutSec: 1, WallTimeoutSec: 2, QueueTimeoutSec: 1, MaxHostSlots: slots}
}

func TestGateRuntimeContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/occgate.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Slots int
			Locks []string
			Queue string
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatalf("fixture: %v", err)
	}
	for _, tc := range fixture.Cases {
		config := t.TempDir()
		synctest.Test(t, func(t *testing.T) {
			p := gateConfig(tc.Slots)
			var names []string
			for range tc.Slots {
				held, ms, err := AcquireGateSlot(config, p)
				if err != nil || ms < 0 {
					t.Fatalf("admission: %d %v", ms, err)
				}
				defer held.Close()
				names = append(names, filepath.Base(held.Name()))
			}
			if !slices.Equal(names, tc.Locks) {
				t.Errorf("held %v want %v", names, tc.Locks)
			}
			start := time.Now()
			_, _, err := AcquireGateSlot(config, p)
			var timeout *GateQueueTimeout
			if !errors.As(err, &timeout) || timeout.Error() != tc.Queue || time.Since(start) != time.Second {
				t.Fatalf("queue: %s %v", time.Since(start), err)
			}
		})
		held, _, err := AcquireGateSlot(config, gateConfig(1))
		if err != nil {
			t.Fatal(err)
		}
		held.Close()
	}
}

func TestGateSlotBoundary(t *testing.T) {
	config := t.TempDir()
	dir := filepath.Join(config, vocab.GateSlotsSubdir)
	if err := ValidateGatePolicy(nil); err != nil {
		t.Fatal(err)
	}
	bad := gateConfig(1)
	bad.IdleTimeoutSec = 3
	if _, _, err := AcquireGateSlot(config, bad); err == nil || !strings.Contains(err.Error(), "idle timeout exceeds wall timeout") {
		t.Fatalf("policy %v", err)
	}
	if err := os.Symlink(t.TempDir(), dir); err != nil {
		t.Fatal(err)
	}
	if _, _, err := AcquireGateSlot(config, gateConfig(1)); err == nil || !strings.Contains(err.Error(), "real gate slots directory") {
		t.Fatalf("symlink %v", err)
	}
	if err := os.Remove(dir); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(dir, nil, 0600); err != nil {
		t.Fatal(err)
	}
	if _, _, err := AcquireGateSlot(config, gateConfig(1)); err == nil {
		t.Fatal("file as directory")
	}
	owner := t.TempDir()
	lock, _, err := AcquireGateSlot(owner, gateConfig(1))
	if err != nil {
		t.Fatal(err)
	}
	ownedDir := filepath.Dir(lock.Name())
	info, err := os.Lstat(ownedDir)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := tryHostSlot(dir, info, 0); err == nil {
		t.Fatal("accepted replaced directory")
	}
	if _, err := checkLockedSlot(dir, info, lock); err == nil {
		t.Fatal("accepted replacement after lock")
	}
	if _, err := lock.Stat(); !errors.Is(err, os.ErrClosed) {
		t.Fatalf("lock leaked: %v", err)
	}
	late, _, err := AcquireGateSlot(owner, gateConfig(1))
	if err != nil {
		t.Fatal(err)
	}
	if _, _, err := admitSlot(late, time.Now(), time.Now(), 1); err == nil {
		t.Fatal("late admission")
	}
	if _, err := late.Stat(); !errors.Is(err, os.ErrClosed) {
		t.Fatalf("late lock leaked: %v", err)
	}
	if err := os.Remove(late.Name()); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(late.Name(), 0700); err != nil {
		t.Fatal(err)
	}
	if _, _, err := AcquireGateSlot(owner, gateConfig(1)); err == nil {
		t.Fatal("directory as lock")
	}
}

func TestGateProcessDeadlines(t *testing.T) {
	p := gateConfig(1)
	file, err := os.CreateTemp(t.TempDir(), "log")
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()
	synctest.Test(t, func(t *testing.T) {
		ctx := t.Context()
		done := make(chan verifyExit, 1)
		done <- verifyExit{code: 7}
		if code, note, err := waitProcess(ctx, done, nil, nil); code != 7 || note != "" || err != nil {
			t.Fatalf("fixed wait: %d %s %v", code, note, err)
		}
		start := time.Now()
		if code, note, err := waitProcess(ctx, done, nil, nil); code != vocab.TurnTimeoutExitCode || note != "" || err != nil || time.Since(start) != time.Second*worktree.VerifyTimeoutSec {
			t.Errorf("fixed timeout: %d %s %v", code, note, err)
		}
		if code, note, err := waitProcess(ctx, done, file, &p); code != vocab.TurnTimeoutExitCode || note != "Gate idle timeout after 1s without output" || err != nil {
			t.Errorf("idle timeout: %d %s %v", code, note, err)
		}
		go func() {
			for range 3 {
				time.Sleep(500 * time.Millisecond)
				if _, err := file.WriteString("progress"); err != nil {
					t.Error(err)
				}
			}
		}()
		if code, note, err := waitProcess(ctx, done, file, &p); code != vocab.TurnTimeoutExitCode || note != "Gate wall timeout after 2s" || err != nil {
			t.Errorf("wall timeout: %d %s %v", code, note, err)
		}
		done <- verifyExit{code: 3}
		if code, note, err := waitProcess(ctx, done, file, &p); code != 3 || note != "" || err != nil {
			t.Errorf("completion: %d %s %v", code, note, err)
		}
		cancelled, cancel := context.WithCancel(ctx)
		cancel()
		if _, _, err := waitProcess(cancelled, done, file, &p); !errors.Is(err, context.Canceled) {
			t.Errorf("cancel: %v", err)
		}
		go func() { time.Sleep(50 * time.Millisecond); file.Close() }()
		if _, _, err := waitProcess(ctx, done, file, &p); !errors.Is(err, os.ErrClosed) {
			t.Errorf("lost log: %v", err)
		}
	})
	dir, err := os.Open(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer dir.Close()
	if _, _, err := waitProcess(t.Context(), nil, dir, &p); err == nil || err.Error() != "Gate activity requires a regular output log" {
		t.Errorf("log type: %v", err)
	}
}
