// Package hooks installs one Go executable behind all three Git hook names.
package hooks

import (
	"bytes"
	"debug/buildinfo"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
)

const executable = ".bbx-check"

var names = [...]string{"pre-commit", "commit-msg", "post-commit"}

// Install publishes the caller's freshly built binary to a standalone checkout.
// Git invokes each link with its original name in os.Args[0].
func Install(root string, env []string, binary string) (err error) {
	git := exec.Command("git", "rev-parse", "--path-format=absolute", "--git-path", "hooks")
	git.Dir, git.Env = root, env
	path, err := git.Output()
	if err != nil {
		return fmt.Errorf("git rev-parse --git-path hooks: %w", err)
	}
	dir := filepath.Join(root, ".git", "hooks")
	if string(path) != dir+"\n" {
		return fmt.Errorf("core.hooksPath or git directory points outside %s: %q", dir, path)
	}
	if err := prepare(dir); err != nil {
		return err
	}

	// A private staging directory serializes installs on the same filesystem.
	stage := filepath.Join(dir, executable+".install")
	if err := os.Mkdir(stage, 0700); err != nil {
		return err
	}
	defer func() { err = errors.Join(err, os.RemoveAll(stage)) }()
	return publish(dir, filepath.Join(stage, executable), binary)
}

func prepare(dir string) error {
	for _, path := range []string{filepath.Dir(dir), dir} {
		info, err := os.Lstat(path)
		if path == dir && os.IsNotExist(err) {
			return os.Mkdir(dir, 0755)
		}
		if err != nil || !info.IsDir() {
			return fmt.Errorf("expected local directory %s", path)
		}
	}
	return nil
}

func publish(dir, stage, binary string) error {
	data, err := os.ReadFile(binary)
	if err != nil {
		return err
	}
	build, err := buildinfo.Read(bytes.NewReader(data))
	if err != nil {
		return fmt.Errorf("%s: expected Go executable: %w", binary, err)
	}
	if err := os.WriteFile(stage, data, 0600); err != nil {
		return err
	}
	return activate(dir, stage, build.Path)
}

func activate(dir, stage, mainPackage string) (err error) {
	// The umask must not silently turn an installed hook into an inert file.
	if err := os.Chmod(stage, 0755); err != nil {
		return err
	}
	target := filepath.Join(dir, executable)
	info, err := os.Lstat(target)
	if os.IsNotExist(err) {
		// Each link is exclusive. Until the final hard link, none can run.
		for _, name := range names {
			link := filepath.Join(dir, name)
			if err := os.Symlink(executable, link); err != nil {
				return fmt.Errorf("refusing to overwrite hook %s: %w", link, err)
			}
			defer func() {
				if err != nil {
					err = errors.Join(err, os.Remove(link))
				}
			}()
		}
		return os.Link(stage, target)
	}
	if err != nil || !info.Mode().IsRegular() || !owned(dir, mainPackage) {
		return fmt.Errorf("refusing to overwrite unmanaged hooks at %s", dir)
	}
	return os.Rename(stage, target)
}

func owned(dir, mainPackage string) bool {
	for _, name := range names {
		if dest, err := os.Readlink(filepath.Join(dir, name)); err != nil || dest != executable {
			return false
		}
	}
	old, err := buildinfo.ReadFile(filepath.Join(dir, executable))
	return err == nil && old.Path == mainPackage
}
