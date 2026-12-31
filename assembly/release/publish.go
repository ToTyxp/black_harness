package release

import (
	"context"
	"errors"
	"fmt"
	"io/fs"
	"log"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"bbx-go/assembly/defaults"
	pool "bbx-go/boxes/codex_runner/defaults"
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

type ReleaseOptions struct {
	RepoRoot, ReleasesDir, PluginsDir, ConfigDir, TargetSHA string
}

// Drain must invoke swap synchronously while the launch lock is held, after
// confirming that the old pool has stopped. A failed drain must not swap.
type Drain func(configDir string, swap func() error, timeoutSec int) error

type Receipt struct {
	OK        bool   `json:"ok"`
	Mode      string `json:"mode"`
	TargetSHA string `json:"target_sha"`
	Current   string `json:"current"`
}

func (o ReleaseOptions) resolved() ReleaseOptions {
	if o.RepoRoot == "" {
		o.RepoRoot = "."
	}
	if o.ReleasesDir == "" {
		o.ReleasesDir = runtimeenv.ResolveReleasesDir(nil)
	}
	if o.PluginsDir == "" {
		o.PluginsDir = runtimeenv.ResolvePluginsDir(nil)
	}
	if o.ConfigDir == "" {
		o.ConfigDir = runtimeenv.ResolveConfigDir(nil)
	}
	o.RepoRoot = canonical(o.RepoRoot)
	o.ReleasesDir = canonical(o.ReleasesDir)
	o.PluginsDir = canonical(o.PluginsDir)
	o.ConfigDir = canonical(o.ConfigDir)
	return o
}

func (o ReleaseOptions) target() (string, error) {
	if o.TargetSHA != "" {
		return o.TargetSHA, nil
	}
	branch, err := git(o.RepoRoot, "symbolic-ref", "-q", "--short", "HEAD")
	if err != nil || strings.TrimSpace(string(branch)) != "main" {
		return "", errors.New("Refusing unpinned publish outside main branch; pass --target-sha")
	}
	dirty, err := git(o.RepoRoot, "status", "--porcelain")
	if err != nil {
		return "", err
	}
	if len(dirty) > 0 {
		return "", errors.New("Refusing publish from dirty working tree")
	}
	head, err := git(o.RepoRoot, "rev-parse", "--verify", "HEAD")
	return strings.TrimSpace(string(head)), err
}

type pair struct {
	current, runtime, conductor string
}

func (o ReleaseOptions) links() pair {
	return pair{filepath.Join(o.ReleasesDir, "current"), filepath.Join(o.PluginsDir, runtimeBundle), filepath.Join(o.PluginsDir, conductorBundle)}
}

func (paths pair) entries() [3]string {
	return [3]string{paths.current, paths.runtime, paths.conductor}
}

func readLink(path string) (string, error) {
	target, err := os.Readlink(path)
	if errors.Is(err, fs.ErrNotExist) {
		return "", nil
	}
	return target, err
}

func (paths pair) capture() (pair, error) {
	var targets [3]string
	for i, path := range paths.entries() {
		target, err := readLink(path)
		if err != nil {
			return pair{}, err
		}
		targets[i] = target
	}
	return pair{targets[0], targets[1], targets[2]}, nil
}

func (paths pair) verify(want pair) error {
	got, err := paths.capture()
	if err != nil {
		return err
	}
	if got != want {
		return errors.New("Release pointer or plugin symlink mismatch")
	}
	return nil
}

// Replace the directory entry, never the target. Real host files are refused.
func setLink(path, target string) error {
	current, err := readLink(path)
	if err != nil || current == target {
		return err
	}
	if target == "" {
		return os.Remove(path)
	}
	dir, err := os.MkdirTemp(filepath.Dir(path), ".bbx-link-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(dir)
	tmp := filepath.Join(dir, "new")
	if err := os.Symlink(target, tmp); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

func (paths pair) apply(state pair) error {
	targets := state.entries()
	for i, path := range paths.entries() {
		if err := setLink(path, targets[i]); err != nil {
			return err
		}
	}
	return paths.verify(state)
}

func writerLock(ctx context.Context, config string) (*os.File, error) {
	if err := os.MkdirAll(config, 0700); err != nil {
		return nil, err
	}
	wait, cancel := context.WithTimeout(ctx, defaults.WriterDrainTimeout)
	defer cancel()
	for {
		lock, err := atomicio.FileLock(filepath.Join(config, defaults.OCCWritersLock), false)
		if !errors.Is(err, syscall.EWOULDBLOCK) {
			return lock, err
		}
		select {
		case <-wait.Done():
			return nil, fmt.Errorf("OCC writers failed to drain before cutover: %w", wait.Err())
		case <-time.After(defaults.WriterDrainPoll):
		}
	}
}

// A failed switch restores the previous links under the same launch lock.
// A smoke failure needs a second drain because a new pool may have started.
func (o ReleaseOptions) cutover(ctx context.Context, final string, drain Drain) (pair, error) {
	paths := o.links()
	previous, err := paths.capture()
	if err != nil {
		return pair{}, err
	}
	next := pair{final, filepath.Join(paths.current, runtimeBundle), filepath.Join(paths.current, conductorBundle)}
	const timeout = int((pool.DrainTimeout + 2*pool.ProcessShutdownTimeout) / time.Second)
	switched := false
	err = drain(o.ConfigDir, func() error {
		if err := paths.apply(next); err != nil {
			return errors.Join(err, paths.apply(previous))
		}
		switched = true
		return nil
	}, timeout)
	if err != nil {
		return pair{}, err
	}
	if !switched {
		return pair{}, errors.New("Pool drain did not switch the release")
	}
	err = SmokeChecks(ctx, o.PluginsDir)
	if err == nil {
		err = paths.verify(next)
	}
	if err == nil {
		return previous, nil
	}
	restoring := false
	restoreErr := drain(o.ConfigDir, func() error {
		restoring = true
		return paths.apply(previous)
	}, timeout)
	if !restoring {
		return pair{}, fmt.Errorf("Smoke failed: %w; 二次排空未完成、指针未回退: %v", err, restoreErr)
	}
	if restoreErr != nil {
		return pair{}, fmt.Errorf("Smoke failed: %w; 指针恢复失败: %v", err, restoreErr)
	}
	return pair{}, err
}

func (o ReleaseOptions) prepare(ctx context.Context) (string, error) {
	target, err := o.target()
	if err != nil {
		return "", err
	}
	final, err := build(ctx, o.RepoRoot, o.ReleasesDir, target, true)
	if err != nil {
		return "", err
	}
	if canonical(runtimeenv.ResolveConfigDir(nil)) != o.ConfigDir {
		return "", errors.New("Set BBX_CONFIG_DIR to the same directory as the publisher")
	}
	current := o.links().current
	if old, err := readLink(current); err != nil {
		return "", err
	} else if old != "" {
		if err := ValidateReleaseSnapshot(runtimeenv.ResolvePath(current)); err != nil {
			return "", fmt.Errorf("Current snapshot: %w", err)
		}
	}
	return final, nil
}

// Publish serializes builders independently from OCC writers. Lock ordering
// matters: a writer already in flight may need to launch a pool before exit.
func Publish(ctx context.Context, cfg ReleaseOptions, drain Drain) (Receipt, error) {
	if drain == nil {
		return Receipt{}, errors.New("Pool drain capability required")
	}
	o := cfg.resolved()
	for _, dir := range []string{o.ReleasesDir, o.PluginsDir} {
		if err := os.MkdirAll(dir, 0755); err != nil {
			return Receipt{}, err
		}
	}
	lock, err := atomicio.FileLock(filepath.Join(o.ReleasesDir, ".publish.lock"), true)
	if err != nil {
		return Receipt{}, err
	}
	defer lock.Close()
	final, err := o.prepare(ctx)
	if err != nil {
		return Receipt{}, fmt.Errorf("Release preparation failed: %w", err)
	}
	writers, err := writerLock(ctx, o.ConfigDir)
	if err != nil {
		return Receipt{}, err
	}
	previous, err := o.cutover(ctx, final, drain)
	if err != nil {
		writers.Close()
		return Receipt{}, fmt.Errorf("Release cutover failed: %w", err)
	}
	retired := retire(o.ReleasesDir, final, previous.current)
	writers.Close()
	for _, path := range retired {
		if err := atomicio.RemoveTreeOwned(path); err != nil {
			log.Printf("Warning: cannot remove %s: %v", path, err)
		}
	}
	return Receipt{true, "publish", filepath.Base(final), o.links().current}, nil
}

func retire(dir, active, previous string) []string {
	if previous != "" && !filepath.IsAbs(previous) {
		previous = filepath.Join(dir, previous)
	}
	if previous != "" {
		previous = canonical(previous)
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		log.Printf("Warning: cannot retire snapshots: %v", err)
	}
	var trash []string
	for _, entry := range entries {
		oid := entry.Name()
		path := filepath.Join(dir, oid)
		if !entry.IsDir() || !vocab.CommitOIDRE.MatchString(oid) || path == active || path == previous {
			continue
		}
		lock, err := buildLock(dir, oid, false)
		if errors.Is(err, syscall.EWOULDBLOCK) {
			continue
		}
		target := filepath.Join(dir, fmt.Sprintf(".trash-%d-%s", os.Getpid(), oid))
		if err == nil {
			err = os.Rename(path, target)
			lock.Close()
		}
		if err != nil {
			log.Printf("Warning: cannot retire %s: %v", path, err)
		} else {
			trash = append(trash, target)
		}
	}
	return trash
}
