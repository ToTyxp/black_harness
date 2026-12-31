package egress

import (
	"crypto/rand"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"unicode/utf8"

	"bbx-go/vocab"
)

// WriteOutputFile replaces a user-requested file in the same directory after
// checking the original leaf, without following a leaf or parent symlink.
func WriteOutputFile(path, content, phase string) error {
	if err := writeOutput(path, content); err != nil {
		return vocab.NewError(phase, "OUTPUT_WRITE_FAILED", fmt.Sprintf("%s: %v", path, err))
	}
	return nil
}

func writeOutput(path, content string) error {
	// Do not lexically clean ".." across a symlink in the supplied path.
	parent, name := filepath.Split(strings.TrimRight(path, "/"))
	if parent == "" {
		parent = "."
	} else if trimmed := strings.TrimRight(parent, "/"); trimmed != "" {
		parent = trimmed
	}
	if err := os.MkdirAll(parent, 0777); err != nil {
		return err
	}
	dir, err := openDirectory(parent)
	if err != nil {
		return err
	}
	defer dir.Close()
	info, err := dir.Lstat(name)
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	if info != nil && !info.Mode().IsRegular() {
		return errors.New("Output path must be a regular file")
	}
	return replaceLeaf(dir, name, content)
}

func openDirectory(parent string) (*os.Root, error) {
	dir, err := os.OpenRoot(parent)
	if err != nil {
		return nil, err
	}
	if err := verifyDirectory(dir, parent); err != nil {
		dir.Close()
		return nil, err
	}
	return dir, nil
}

// Compare the non-following path identity to the open directory. Subsequent
// checks and the final rename are relative to this handle, even if it moves.
func verifyDirectory(dir *os.Root, parent string) error {
	original, err := os.Lstat(parent)
	if err != nil {
		return err
	}
	pinned, err := dir.Stat(".")
	if err != nil {
		return err
	}
	if !os.SameFile(original, pinned) {
		return errors.New("Output directory changed or is a symbolic link")
	}
	return nil
}

func replaceLeaf(dir *os.Root, name, content string) (err error) {
	var id [16]byte
	rand.Read(id[:])
	tmp := fmt.Sprintf(".bbx-out-%x", id)
	f, err := dir.OpenFile(tmp, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return err
	}
	defer func() {
		if err != nil {
			err = errors.Join(err, dir.Remove(tmp))
		}
	}()
	if err = errors.Join(writeText(f, content), f.Close()); err != nil {
		return err
	}
	return dir.Rename(tmp, name)
}

func writeText(f *os.File, content string) error {
	if !utf8.ValidString(content) {
		return errors.New("Invalid UTF-8 output")
	}
	_, err := f.WriteString(content)
	return err
}
