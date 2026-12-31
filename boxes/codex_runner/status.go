// Package codexrunner implements the CodexRunnerPort client of the local warm pool.
package codexrunner

import (
	"errors"
	"fmt"
	"maps"
	"math"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"syscall"

	"bbx-go/boxes/codex_runner/apphold"
	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/boxes/codex_runner/home"
	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/boxes/codex_runner/transport"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/runtimeenv"
)

type message = protocol.Message

type RunnerOptions struct {
	ConfigDir, SnapshotRoot, TurnTmpRoot string
	ApprovalHandler                      runner.ApprovalHandler
	ProxyCheck                           home.ProxyCheck
	Transport                            transport.PoolTransport
	SeatbeltDeniedPaths                  runner.SeatbeltDenyLookup
	SandboxResolver                      runner.TurnSandboxResolver
}

type CodexRunner struct{ options RunnerOptions }

func New(options RunnerOptions) (*CodexRunner, error) {
	if options.ConfigDir == "" {
		options.ConfigDir, _ = runtimeenv.RuntimeDirs(nil)
	}
	var executableErr, cacheErr error
	if options.SnapshotRoot == "" {
		var exe string
		exe, executableErr = os.Executable()
		options.SnapshotRoot = filepath.Dir(filepath.Dir(exe))
	}
	if options.TurnTmpRoot == "" {
		options.TurnTmpRoot, cacheErr = runtimeenv.ResolveCacheDir("bbx-turn-tmp", nil)
	}
	if options.Transport == nil {
		options.Transport = transport.UnixPoolTransport{}
	}
	var dirErr error
	options.ConfigDir, dirErr = filepath.Abs(runtimeenv.ExpandHostPath(options.ConfigDir, nil, ""))
	return &CodexRunner{options}, errors.Join(dirErr, executableErr, cacheErr)
}

func (r *CodexRunner) tryLock(name string, create bool) (*os.File, error) {
	flags := syscall.O_NOFOLLOW | syscall.O_NONBLOCK
	if create {
		flags |= os.O_RDWR | os.O_CREATE
	}
	path := filepath.Join(r.options.ConfigDir, name)
	file, err := os.OpenFile(path, flags, 0600)
	if err != nil {
		return nil, err
	}
	if err := claimLock(file, path); err != nil {
		file.Close()
		if errors.Is(err, syscall.EWOULDBLOCK) {
			return nil, nil
		}
		return nil, err
	}
	return file, nil
}

func claimLock(file *os.File, path string) error {
	info, err := file.Stat()
	if err != nil || !info.Mode().IsRegular() || info.Sys().(*syscall.Stat_t).Uid != uint32(os.Getuid()) {
		return fmt.Errorf("Invalid Codex pool lock: %s", filepath.Base(path))
	}
	visible, err := os.Lstat(path)
	if err != nil || info.Mode() != 0600 || !os.SameFile(info, visible) {
		return errors.New("Invalid Codex pool lock file permissions")
	}
	return syscall.Flock(int(file.Fd()), syscall.LOCK_EX|syscall.LOCK_NB)
}

func nonblank(v any) bool {
	s, ok := v.(string)
	return ok && strings.TrimSpace(s) != ""
}

func measurement(status message, key string) (*float64, bool) {
	value, present := status[key]
	if value == nil {
		return nil, present
	}
	rate, ok := value.(float64)
	if n, integer := value.(int); integer {
		rate = float64(n)
		ok = true
	}
	return &rate, ok && rate >= 0 && rate <= math.MaxFloat64 && (key != "cache_hit_rate" || rate <= 1)
}

func liveStatus(status message) (runner.PoolLiveSnapshot, bool) {
	stopping, ok := status["stopping"].(bool)
	pid, _ := status["pid"].(int)
	live, array := status["live_turns"].([]any)
	tokens, valid := measurement(status, "recent_tok_per_sec")
	cache, ratio := measurement(status, "cache_hit_rate")
	if status["running"] != true || !ok || pid <= 0 || !nonblank(status["pool_instance_id"]) || !nonblank(status["snapshot_root"]) ||
		!array || status["active_turns"] != len(live) || !valid || !ratio {
		return runner.PoolLiveSnapshot{}, false
	}
	result := runner.NewPoolLiveSnapshot(true)
	pool := status["pool_instance_id"].(string)
	result.Stopping, result.PID, result.PoolInstanceID = stopping, &pid, &pool
	result.SnapshotRoot = status["snapshot_root"].(string)
	result.ActiveTurns = len(live)
	result.RecentTokPerSec, result.CacheHitRate = tokens, cache
	for _, entry := range live {
		row, ok := entry.(message)
		if !ok {
			return runner.PoolLiveSnapshot{}, false
		}
		result.LiveTurns = append(result.LiveTurns, row)
	}
	return result, true
}

func (r *CodexRunner) status() message {
	return transport.Control(r.options.Transport, r.options.ConfigDir, "status", defaults.ControlTimeout)
}

func (r *CodexRunner) ReadPoolLiveStatus() (runner.PoolLiveSnapshot, error) {
	if snapshot, ok := liveStatus(r.status()); ok {
		return snapshot, nil
	}
	idle := runner.NewPoolLiveSnapshot(false)
	lock, err := r.tryLock(transport.Lock, false)
	if lock != nil {
		lock.Close()
	} else if !os.IsNotExist(err) {
		idle.Reachable = false
		idle.Error = "pool_unreachable"
	}
	return idle, nil
}

type sandboxPath struct{ cwd, tmp string }

func sandboxPaths(status message) []sandboxPath {
	live, ok := liveStatus(status)
	items, list := status["active_sandboxes"].([]any)
	if !ok || !list || len(items) < live.ActiveTurns {
		return nil
	}
	paths := make([]sandboxPath, 0, len(items))
	for _, raw := range items {
		item, _ := raw.(message)
		cwd, _ := item["cwd"].(string)
		tmp, _ := item["turn_tmp"].(string)
		if value, has := item["turn_tmp"]; !has || !filepath.IsAbs(cwd) || value != nil && !filepath.IsAbs(tmp) {
			return nil
		}
		paths = append(paths, sandboxPath{cwd, tmp})
	}
	return paths
}

func (r *CodexRunner) sandboxLiveness() []sandboxPath {
	status := r.status()
	if status["running"] == true {
		return sandboxPaths(status)
	}
	if status["running"] != false {
		return nil
	}
	lock, err := r.tryLock(transport.Lock, false)
	if lock == nil && !os.IsNotExist(err) {
		return nil
	}
	if lock != nil {
		defer lock.Close()
	}
	if released, err := apphold.Released(r.options.ConfigDir); !released && !os.IsNotExist(err) {
		return nil
	}
	return []sandboxPath{}
}

// A nil slice preserves all checkouts when liveness cannot be established.
func (r *CodexRunner) ActiveCOWPaths() ([]string, error) {
	live := r.sandboxLiveness()
	if live == nil {
		return nil, nil
	}
	paths := map[string]bool{}
	for _, entry := range live {
		paths[entry.cwd] = true
	}
	return append([]string{}, slices.Sorted(maps.Keys(paths))...), nil
}

func (r *CodexRunner) Probe() (runner.ProbeSnapshot, error) {
	path, binErr := home.Executable()
	_, proxyErr := home.ProxyPreflight(r.options.ProxyCheck)
	var detail []string
	for _, err := range []error{binErr, proxyErr} {
		if err != nil {
			detail = append(detail, err.Error())
		}
	}
	status, err := r.ReadPoolLiveStatus()
	return runner.ProbeSnapshot{OK: path != "" && proxyErr == nil, ProxyOK: proxyErr == nil, CodexBin: path, Pool: &status, Detail: strings.Join(detail, ". ")}, err
}
