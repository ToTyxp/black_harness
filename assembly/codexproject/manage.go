package codexproject

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"syscall"
	"time"

	"bbx-go/assembly/defaults"
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/runtimeenv"
)

const (
	excludeBlock   = "# BBX Codex mode (local)\n/" + Hooks + "\n"
	projectTimeout = defaults.HookTimeoutSec * time.Second
	lockPoll       = 50 * time.Millisecond
	trustMessage   = "Use Codex /hooks to review new or changed project hooks."
)

type writer func(string, []byte, fs.FileMode) error

func git(repo string, optional bool, args ...string) (string, error) {
	ctx, cancel := context.WithTimeout(context.Background(), projectTimeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, "git", append([]string{"--no-optional-locks", "-C", repo}, args...)...)
	cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "HOME=" + os.Getenv("HOME"), "TMPDIR=" + os.Getenv("TMPDIR"), "GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL=/dev/null"}
	stdout, err := cmd.Output()
	if err != nil {
		var failure *exec.ExitError
		if !errors.As(err, &failure) {
			return "", err
		}
		if optional && failure.ExitCode() == 1 {
			return "", nil
		}
		return "", errors.New(strings.TrimSpace(string(failure.Stderr)))
	}
	return strings.TrimRight(string(stdout), "\n"), nil
}

func tracked(repo string) (bool, error) {
	head, err := git(repo, true, "rev-parse", "--quiet", "--verify", "HEAD")
	if err != nil {
		return false, err
	}
	args := []string{"ls-files"}
	if head != "" {
		args = append(args, "--with-tree=HEAD")
	}
	names, err := git(repo, false, append(args, "--", Hooks)...)
	return names != "", err
}

func lockProject(file *os.File, timeout time.Duration) error {
	deadline := time.Now().Add(timeout)
	for {
		err := syscall.Flock(int(file.Fd()), syscall.LOCK_EX|syscall.LOCK_NB)
		if !errors.Is(err, syscall.EWOULDBLOCK) {
			return err
		}
		if !time.Now().Before(deadline) {
			return errors.New("Timed out locking the Codex project")
		}
		time.Sleep(lockPoll)
	}
}

func replace(path string, old, next []byte, write writer) error {
	current, err := readLocal(path)
	if err != nil || !reflect.DeepEqual(current, old) {
		return fmt.Errorf("Concurrent change: %s", path)
	}
	if reflect.DeepEqual(old, next) {
		return nil
	}
	if next == nil {
		return os.Remove(path)
	}
	return publish(path, old, next, write)
}

// publish preserves the mode of an existing file and its bytes on sync failure.
func publish(path string, old, next []byte, write writer) error {
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		return err
	}
	mode := fs.FileMode(0600)
	if old != nil {
		info, err := os.Stat(path)
		if err != nil {
			return err
		}
		mode = info.Mode().Perm()
	}
	if err := write(path, next, mode); err != nil {
		// A failed directory sync may leave the replacement visible. Undo
		// our own bytes only and never remove an intervening user's edit.
		if actual, readErr := readLocal(path); readErr == nil && reflect.DeepEqual(actual, next) {
			if old == nil {
				return errors.Join(err, os.Remove(path), atomicio.SyncDirectory(filepath.Dir(path)))
			}
			return errors.Join(err, write(path, old, mode))
		}
		return err
	}
	return nil
}

func removeExclude(old []byte) ([]byte, error) {
	before, after, _ := bytes.Cut(old, []byte(excludeBlock))
	if len(before) == 0 {
		if len(after) == 0 {
			return nil, nil
		}
		return after, nil
	}
	if before[len(before)-1] != '\n' {
		return nil, errors.New("Malformed BBX info/exclude entry")
	}
	original := before[:len(before)-1]
	if len(original) > 0 && len(after) > 0 && !bytes.HasSuffix(original, []byte("\n")) &&
		!bytes.HasPrefix(after, []byte("\n")) && !bytes.HasPrefix(after, []byte("\r\n")) {
		original = before
	}
	// An empty original file must stay present, unlike a missing one.
	return bytes.Join([][]byte{original, after}, nil), nil
}

func updateExclude(old []byte, enabled bool) ([]byte, error) {
	count := bytes.Count(old, []byte(excludeBlock))
	if count > 1 {
		return nil, errors.New("Conflicting BBX info/exclude entry")
	}
	if !enabled && count == 1 {
		return removeExclude(old)
	}
	if enabled && count == 0 {
		if old == nil {
			return []byte(excludeBlock), nil
		}
		return slices.Concat(old, []byte("\n"+excludeBlock)), nil
	}
	return old, nil
}

func toggleHooks(hooks, groups map[string]any, enabled bool) {
	for event, group := range groups {
		rows, _ := hooks[event].([]any)
		if enabled {
			hooks[event] = append(rows, group)
		} else {
			rows = slices.DeleteFunc(rows, func(row any) bool { return reflect.DeepEqual(row, group) })
			if len(rows) == 0 {
				delete(hooks, event)
			} else {
				hooks[event] = rows
			}
		}
	}
}

func encodeConfig(config, hooks map[string]any) ([]byte, error) {
	if len(config) == 1 && len(hooks) == 0 {
		return nil, nil
	}
	indent := "  "
	data, err := jsonstrict.MarshalWith(config, jsonstrict.Options{Indent: &indent})
	return append(data, '\n'), err
}

func releaseReady(current string) bool {
	for _, name := range []string{Entry, Prompt} {
		path := filepath.Join(current, name)
		info, err := os.Stat(path)
		if err != nil || !info.Mode().IsRegular() || info.Mode().Perm()&0222 != 0 {
			return false
		}
		// Check the caller's execute access. A bit belonging to another
		// permission class alone cannot make the hook runnable.
		const execute = 1 // POSIX X_OK
		if name == Entry && syscall.Access(path, execute) != nil {
			return false
		}
	}
	return true
}

func apply(repo string, enabled bool, old, ignored []byte, config map[string]any, write writer) error {
	next := old
	if config != nil {
		hooks := config["hooks"].(map[string]any)
		encoded, err := encodeConfig(config, hooks)
		if err != nil {
			return err
		}
		next = encoded
	}
	path := filepath.Join(repo, Hooks)
	exclude := filepath.Join(repo, ".git", "info", "exclude")
	trackedFile, err := tracked(repo)
	if err != nil {
		return err
	}
	if trackedFile {
		return fmt.Errorf("Refusing to modify tracked %s", Hooks)
	}
	updated, err := updateExclude(ignored, enabled)
	if err != nil {
		return err
	}
	if err := replace(exclude, ignored, updated, write); err != nil {
		return err
	}
	if enabled {
		// --quiet has empty stdout for both outcomes. Ask for the matched
		// path so an unignored hook remains distinguishable.
		var matched string
		matched, err = git(repo, true, "check-ignore", "--", Hooks)
		if err == nil && matched == "" {
			err = fmt.Errorf("Git ignore rules expose %s", Hooks)
		}
	}
	if err == nil {
		err = replace(path, old, next, write)
	}
	if err != nil {
		if current, readErr := readLocal(path); readErr == nil && reflect.DeepEqual(current, old) {
			return errors.Join(err, replace(exclude, updated, ignored, write))
		}
	}
	return err
}

func manage(repo, current, action string, write writer) (map[string]any, error) {
	raw, err := readLocal(filepath.Join(repo, Hooks))
	if err != nil {
		return nil, err
	}
	ignored, err := readLocal(filepath.Join(repo, ".git", "info", "exclude"))
	if err != nil {
		return nil, err
	}
	config, err := ParseConfig(raw)
	if err != nil {
		return nil, err
	}
	hooks, ok := config["hooks"].(map[string]any)
	if !ok {
		hooks = map[string]any{}
		config["hooks"] = hooks
	}
	groups := ProjectHooks(repo, current)
	enabled, repaired, err := inspect(hooks, groups, action != "status")
	if err != nil {
		return nil, err
	}
	ready := releaseReady(current)
	if action == "enable" && !ready {
		return nil, fmt.Errorf("Missing read-only Codex release assets in %s", current)
	}
	toggle := enabled != (action == "enable")
	changed := action != "status" && (toggle || repaired || enabled != bytes.Contains(ignored, []byte(excludeBlock)))
	if changed {
		enabled = action == "enable"
		if toggle {
			toggleHooks(hooks, groups, enabled)
		}
		if !toggle && !repaired {
			config = nil
		}
		if err := apply(repo, enabled, raw, ignored, config, write); err != nil {
			return nil, err
		}
	}
	var trust any
	if enabled {
		trust = trustMessage
	}
	return map[string]any{"ok": true, "repo": repo, "enabled": enabled, "changed": changed, "release_ready": ready, "trust": trust}, nil
}

func checkout(raw string) (string, error) {
	expanded := runtimeenv.ExpandHostPath(raw, nil, runtimeenv.ResolveHostHome(nil))
	resolved, err := filepath.EvalSymlinks(expanded)
	if err != nil {
		return "", err
	}
	repo := runtimeenv.ResolveCanonicalPath(resolved)
	out, err := git(repo, false, "rev-parse", "--show-toplevel", "--absolute-git-dir", "--path-format=absolute", "--git-common-dir")
	if err != nil {
		return "", err
	}
	lines := strings.Split(out, "\n")
	if len(lines) != 3 || lines[0] != repo || lines[1] != lines[2] || lines[1] != filepath.Join(repo, ".git") || !MainCheckout(repo, repo) {
		return "", errors.New("Expected the primary Git checkout root")
	}
	return repo, nil
}

// Manage updates only a primary checkout under its Git-directory lock.
func Manage(action, raw string) (map[string]any, error) {
	if action != "enable" && action != "disable" && action != "status" {
		return nil, errors.New("Invalid Codex mode action")
	}
	repo, err := checkout(raw)
	if err != nil {
		return nil, err
	}
	return manageCheckout(action, repo, projectTimeout)
}

func manageCheckout(action, repo string, timeout time.Duration) (map[string]any, error) {
	file, err := os.OpenFile(filepath.Join(repo, ".git"), os.O_RDONLY|syscall.O_DIRECTORY|syscall.O_NOFOLLOW, 0)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	if err := lockProject(file, timeout); err != nil {
		return nil, err
	}
	return manage(repo, filepath.Join(runtimeenv.ResolveReleasesDir(nil), "current"), action, atomicio.WriteBytesAtomic)
}
