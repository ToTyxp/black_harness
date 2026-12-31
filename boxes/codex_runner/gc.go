package codexrunner

import (
	"crypto/rand"
	"encoding/hex"
	"os"
	"path/filepath"
	"strings"
	"syscall"

	"bbx-go/boxes/codex_runner/home"
	"bbx-go/boxes/codex_runner/stops"
	"bbx-go/boxes/codex_runner/transport"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/runtimeenv"
)

// Hold all three ownership locks from the check through the final mutation.
func (r *CodexRunner) offline(create bool, operation func() error) (bool, error) {
	for _, name := range []string{transport.LaunchLock, transport.Lock, "app-hold.lock"} {
		lock, err := r.tryLock(name, create)
		if !create && os.IsNotExist(err) {
			continue
		}
		if err != nil || lock == nil {
			return false, err
		}
		defer lock.Close()
	}
	return true, operation()
}

func (r *CodexRunner) FenceOfflineUnstarted(id runner.AttemptIdentity) (runner.StopConfirmation, error) {
	config := r.options.ConfigDir
	proof := runner.StopConfirmation{Reason: "binding_unknown"}
	err := home.PrivateDirectory(config)
	if err == nil {
		_, err = r.offline(true, func() error {
			found, err := stops.HasRecord(config, id)
			if err != nil || found {
				return err
			}
			var token [16]byte
			rand.Read(token[:])
			proof, err = stops.RecordUnstarted(config, id, hex.EncodeToString(token[:]))
			return err
		})
	}
	if err != nil {
		return runner.StopConfirmation{Reason: "pool_unavailable"}, nil
	}
	return proof, nil
}

func directDirectory(path string) bool {
	info, err := os.Lstat(path)
	return err == nil && info.IsDir()
}

func coldLogs(dir string, apply bool) ([]string, error) {
	logs := []string{}
	if !directDirectory(dir) {
		return logs, nil
	}
	var size int64
	for _, suffix := range []string{"", "-wal", "-shm"} {
		p := filepath.Join(dir, "logs_2.sqlite"+suffix)
		info, err := os.Lstat(p)
		if os.IsNotExist(err) {
			continue
		}
		if err != nil {
			return nil, err
		}
		if !info.Mode().IsRegular() || info.Sys().(*syscall.Stat_t).Uid != uint32(os.Getuid()) {
			return []string{}, nil
		}
		size += info.Size()
		logs = append(logs, p)
	}
	if size < runner.CodexHomeMaxLogDBBytes {
		return []string{}, nil
	}
	if apply {
		return logs, removeLogs(dir, logs)
	}
	return logs, nil
}

func removeLogs(dir string, logs []string) error {
	for i := len(logs) - 1; i >= 0; i-- {
		if err := syscall.Unlink(logs[i]); err != nil {
			return err
		}
	}
	return atomicio.SyncDirectory(dir)
}

type candidate struct {
	path     string
	original os.FileInfo
}

func tempCandidates(root string) ([]candidate, error) {
	if !directDirectory(root) {
		return nil, nil
	}
	root = runtimeenv.ResolvePath(root)
	entries, err := os.ReadDir(root)
	if err != nil {
		return nil, err
	}
	return inspectCandidates(root, entries)
}

func inspectCandidates(root string, entries []os.DirEntry) ([]candidate, error) {
	var found []candidate
	for _, entry := range entries {
		if !strings.HasPrefix(entry.Name(), "turn-") || entry.Name() == "turn-stops" {
			continue
		}
		path := filepath.Join(root, entry.Name())
		info, err := os.Lstat(path)
		if os.IsNotExist(err) {
			continue
		}
		if err != nil {
			return nil, err
		}
		if info.IsDir() {
			found = append(found, candidate{path, info})
		}
	}
	return found, nil
}

func (r *CodexRunner) sweep(candidates []candidate, apply bool) ([]string, []string, error) {
	prefix := runtimeenv.SandboxPrefix("turn", r.options.ConfigDir)
	live := r.sandboxLiveness()
	active := map[string]bool{}
	for _, s := range live {
		if s.tmp != "" {
			active[runtimeenv.ResolveCanonicalPath(s.tmp)] = true
		}
	}
	reclaimed, retained := []string{}, []string{}
	for _, entry := range candidates {
		path := entry.path
		if !strings.HasPrefix(filepath.Base(path), prefix) || live == nil || active[runtimeenv.ResolveCanonicalPath(path)] {
			retained = append(retained, path)
			continue
		}
		if apply {
			current, err := os.Lstat(path)
			if os.IsNotExist(err) {
				continue
			}
			if err != nil {
				return nil, nil, err
			}
			if !os.SameFile(current, entry.original) {
				retained = append(retained, path)
				continue
			}
			if err := atomicio.RemoveTreeOwned(path); err != nil && !os.IsNotExist(err) {
				return nil, nil, err
			}
		}
		reclaimed = append(reclaimed, path)
	}
	return reclaimed, retained, nil
}

func (r *CodexRunner) GC(apply bool) (map[string]any, error) {
	candidates, err := tempCandidates(runtimeenv.ExpandHostPath(r.options.TurnTmpRoot, nil, ""))
	if err != nil {
		return nil, err
	}
	reclaimed, retained, err := r.sweep(candidates, apply)
	if err != nil {
		return nil, err
	}
	starts, logs := []string{}, []string{}
	if config := r.options.ConfigDir; directDirectory(config) {
		_, err = r.offline(apply, func() error {
			covered, err := stops.CoveredStarts(config, apply)
			if err != nil {
				return err
			}
			starts = append(starts, covered...)
			logs, err = coldLogs(filepath.Join(config, "codex-home"), apply)
			return err
		})
		if err != nil {
			return nil, err
		}
	}
	return message{"applied": apply, "turn_tmp": reclaimed, "retained": retained, "turn_starts": starts, "logs_2": logs}, nil
}
