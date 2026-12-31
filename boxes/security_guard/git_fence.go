package securityguard

import (
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"strings"
	"syscall"

	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

const (
	maxObjectSubdirs     = 2
	gitObjectDirectory   = -1 // Only objects/ may contain both loose files and fan-out directories.
	commonDirectoryError = "Git common directory must be the selected directory"
)

func hasObjectOverride() bool {
	for _, key := range []string{"GIT_DIR", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_QUARANTINE_PATH"} {
		if _, ok := os.LookupEnv(key); ok {
			return true
		}
	}
	return false
}

// CheckGitFence requires an independent Git object store before admitting a repo.
func CheckGitFence(repoGit string) error {
	if hasObjectOverride() {
		return vocab.NewError("git_fence", "ALTERNATES_DENY", "Git directory and object store overrides must be unset")
	}
	if err := checkAdminDirectory(repoGit); err != nil {
		return vocab.NewError("git_fence", "GIT_DIRECTORY_DENY", fmt.Sprintf("Unsafe Git directory %s. %v", repoGit, err))
	}
	return nil
}

// os.Root keeps descendant operations relative to an open descriptor. Check
// that opening a directory actually selected the entry inspected by Lstat.
func openGitDirectory(parent *os.Root, path string) (*os.Root, error) {
	lstat, open := os.Lstat, os.OpenRoot
	if parent != nil {
		lstat, open = parent.Lstat, parent.OpenRoot
	}
	before, err := lstat(path)
	if err != nil {
		return nil, err
	}
	if !before.IsDir() {
		return nil, errors.New("Git object directories must be local directories")
	}
	dir, err := open(path)
	if err != nil {
		return nil, err
	}
	return verifyGitDirectory(dir, before)
}

func verifyGitDirectory(dir *os.Root, before fs.FileInfo) (*os.Root, error) {
	actual, err := dir.Stat(".")
	if err != nil || !os.SameFile(before, actual) {
		dir.Close()
		return nil, errors.New("Git directory changed during inspection")
	}
	return dir, nil
}

func checkAdminDirectory(path string) error {
	dir, err := openGitDirectory(nil, strings.TrimRight(path, "/"))
	if err != nil {
		return err
	}
	defer dir.Close()
	for _, name := range []string{"HEAD", "config"} {
		info, err := dir.Lstat(name)
		if err != nil || !info.Mode().IsRegular() {
			return fmt.Errorf("Git %s must be a local regular file", name)
		}
	}
	if err = checkCommonDir(dir); err != nil {
		return err
	}
	return checkObjectDir(dir, "objects", gitObjectDirectory)
}

func checkCommonDir(dir *os.Root) error {
	entry, err := dir.Lstat("commondir")
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil || !entry.Mode().IsRegular() {
		return errors.New(commonDirectoryError)
	}
	file, err := dir.OpenFile("commondir", os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return err
	}
	defer file.Close()
	return checkCommonFile(file, entry)
}

func checkCommonFile(file *os.File, entry fs.FileInfo) error {
	current, err := file.Stat()
	if err != nil || !os.SameFile(current, entry) {
		return errors.New(commonDirectoryError)
	}
	data, err := io.ReadAll(io.LimitReader(file, 5))
	if err != nil || !selectsSelf(string(data)) {
		return errors.New(commonDirectoryError)
	}
	return nil
}

func selectsSelf(value string) bool {
	return value == "." || value == ".\n" || value == ".\r\n"
}

// The top-level objects directory has a different shape from its members.
func checkObjectDir(parent *os.Root, name string, depth int) error {
	dir, err := openGitDirectory(parent, name)
	if err != nil {
		return err
	}
	defer dir.Close()
	return checkObjectEntries(dir, depth)
}

func checkObjectEntries(dir *os.Root, depth int) error {
	entries, err := fs.ReadDir(dir.FS(), ".")
	if err != nil {
		return err
	}
	for _, entry := range entries {
		if err := checkObjectEntry(dir, entry.Name(), depth); err != nil {
			return err
		}
	}
	return nil
}

func checkObjectEntry(dir *os.Root, name string, depth int) error {
	kind := pathrules.Fold(name)
	if depth != gitObjectDirectory && (kind == "alternates" || kind == "http-alternates") {
		return errors.New("Git object alternates are forbidden")
	}
	info, err := dir.Lstat(name)
	if err != nil {
		return err
	}
	managed := depth == gitObjectDirectory && (kind == "info" || kind == "pack")
	if info.Mode().IsRegular() && !managed {
		return nil
	}
	if depth == gitObjectDirectory {
		if !info.IsDir() {
			return errors.New("Git object directories must be local directories")
		}
		childDepth := 0
		if managed {
			childDepth = maxObjectSubdirs
		}
		return checkObjectDir(dir, name, childDepth)
	}
	if !info.IsDir() || depth == 0 {
		return errors.New("Git object entries must be local regular files")
	}
	return checkObjectDir(dir, name, depth-1)
}
