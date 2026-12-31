package worktree_occ

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"syscall"
	"time"

	"bbx-go/contracts/policies/reviewpolicy"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/vocab"
)

const (
	gateQueuePoll    = 100 * time.Millisecond
	gateActivityPoll = 200 * time.Millisecond
)

type GateQueueTimeout struct{ Seconds int }

func (e *GateQueueTimeout) Error() string {
	return fmt.Sprintf("Gate queue timeout after %ds waiting for a host slot", e.Seconds)
}

func ValidateGatePolicy(p *reviewpolicy.GateExecutionPolicy) error {
	if p == nil {
		return nil
	}
	return reviewpolicy.ValidateGateExecutionPolicy(*p)
}

// AcquireGateSlot returns the held sidecar and elapsed queue milliseconds.
// Close the descriptor to release the slot. Its directory and lock file persist.
func AcquireGateSlot(config string, p reviewpolicy.GateExecutionPolicy) (*os.File, int, error) {
	if err := ValidateGatePolicy(&p); err != nil {
		return nil, 0, err
	}
	start := time.Now()
	deadline := start.Add(time.Duration(p.QueueTimeoutSec) * time.Second)
	dir := filepath.Join(config, vocab.GateSlotsSubdir)
	if err := os.MkdirAll(dir, 0700); err != nil {
		return nil, 0, err
	}
	info, err := os.Lstat(dir)
	if err != nil || !info.IsDir() {
		return nil, 0, fmt.Errorf("Expected a real gate slots directory: %s", dir)
	}
	for {
		for i := 0; i < p.MaxHostSlots && time.Now().Before(deadline); i++ {
			held, err := tryHostSlot(dir, info, i)
			if errors.Is(err, syscall.EWOULDBLOCK) {
				continue
			}
			if err != nil {
				return nil, 0, err
			}
			return admitSlot(held, start, deadline, p.QueueTimeoutSec)
		}
		remaining := time.Until(deadline)
		if remaining <= 0 {
			return nil, 0, &GateQueueTimeout{p.QueueTimeoutSec}
		}
		time.Sleep(min(gateQueuePoll, remaining))
	}
}

func admitSlot(held *os.File, start, deadline time.Time, seconds int) (*os.File, int, error) {
	now := time.Now()
	if !now.Before(deadline) {
		return nil, 0, errors.Join(&GateQueueTimeout{seconds}, held.Close())
	}
	return held, int(now.Sub(start).Milliseconds()), nil
}

func tryHostSlot(dir string, original os.FileInfo, index int) (*os.File, error) {
	if err := sameSlotsDir(dir, original); err != nil {
		return nil, err
	}
	held, err := atomicio.FileLock(filepath.Join(dir, fmt.Sprintf("slot-%d.lock", index)), false)
	if err != nil {
		return nil, err
	}
	return checkLockedSlot(dir, original, held)
}

func checkLockedSlot(dir string, original os.FileInfo, held *os.File) (*os.File, error) {
	if err := sameSlotsDir(dir, original); err != nil {
		return nil, errors.Join(err, held.Close())
	}
	return held, nil
}

func sameSlotsDir(dir string, original os.FileInfo) error {
	info, err := os.Lstat(dir)
	if err != nil || !os.SameFile(original, info) {
		return fmt.Errorf("Gate slots directory replaced: %s", dir)
	}
	return nil
}

type verifyExit struct {
	code int
	err  error
}

func gateLogSize(log *os.File) (int64, error) {
	info, err := log.Stat()
	if err != nil {
		return 0, err
	}
	if !info.Mode().IsRegular() {
		return 0, errors.New("Gate activity requires a regular output log")
	}
	return info.Size(), nil
}

// The launcher owns termination and reaping. A successful shell can still
// have descendants using the checkout after the wait completes.
func waitProcess(ctx context.Context, done <-chan verifyExit, log *os.File, p *reviewpolicy.GateExecutionPolicy) (int, string, error) {
	if p == nil {
		exit, ready := waitUntil(ctx, done, worktree.VerifyTimeoutSec*time.Second)
		if !ready {
			return vocab.TurnTimeoutExitCode, "", nil
		}
		return exit.code, "", exit.err
	}
	start := time.Now()
	lastActivity := start
	lastSize, err := gateLogSize(log)
	if err != nil {
		return 0, "", err
	}
	for {
		size, err := gateLogSize(log)
		if err != nil {
			return 0, "", err
		}
		now := time.Now()
		if size > lastSize {
			lastActivity = now
		}
		lastSize = size
		wall := time.Duration(p.WallTimeoutSec)*time.Second - now.Sub(start)
		idle := time.Duration(p.IdleTimeoutSec)*time.Second - now.Sub(lastActivity)
		if wall <= 0 {
			return vocab.TurnTimeoutExitCode, fmt.Sprintf("Gate wall timeout after %ds", p.WallTimeoutSec), nil
		}
		if idle <= 0 {
			return vocab.TurnTimeoutExitCode, fmt.Sprintf("Gate idle timeout after %ds without output", p.IdleTimeoutSec), nil
		}
		if exit, ready := waitUntil(ctx, done, min(gateActivityPoll, wall, idle)); ready {
			return exit.code, "", exit.err
		}
	}
}

func waitUntil(ctx context.Context, done <-chan verifyExit, d time.Duration) (verifyExit, bool) {
	select {
	case exit := <-done:
		return exit, true
	case <-ctx.Done():
		return verifyExit{err: ctx.Err()}, true
	case <-time.After(d):
		return verifyExit{}, false
	}
}
