// Package receipt binds the tree checked by pre-commit to the commit Git created.
package receipt

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"unicode"
)

var heading = regexp.MustCompile(`^[a-z][a-z0-9-]*\([\pL\pN][\pL\pN_.\-/]*\):([^[:space:][:cntrl:]][^[:cntrl:]]*)$`)

// Title checks the subject only. A body cannot supply missing Chinese text.
func Title(message string) error {
	line, _, _ := strings.Cut(message, "\n")
	match := heading.FindStringSubmatch(strings.TrimSuffix(line, "\r"))
	if match == nil || !strings.ContainsFunc(match[1], func(r rune) bool { return unicode.Is(unicode.Han, r) }) {
		return fmt.Errorf("提交标题应为 <type>(<scope>):中文短述，实际为 %q", line)
	}
	return nil
}

// Message checks the file passed to Git's commit-msg hook.
func Message(path string) error {
	data, err := os.ReadFile(path)
	if err != nil {
		return fmt.Errorf("读取提交标题: %w", err)
	}
	return Title(string(data))
}

const (
	pending  = "bbx/pending"
	lock     = pending + ".lock"
	receipts = "bbx/receipts"
)

// Serialize replacement and consumption. A later pre-commit must not replace
// pending between the post-commit comparison and the rename.
func withPending(root string, change func(*os.Root) error) (err error) {
	dir, err := os.OpenRoot(filepath.Join(root, ".git"))
	if err != nil {
		return err
	}
	defer dir.Close()
	if err := dir.MkdirAll(receipts, 0700); err != nil {
		return err
	}
	if err := dir.Mkdir(lock, 0700); err != nil {
		return err
	}
	defer func() { err = errors.Join(err, dir.RemoveAll(lock)) }()
	return change(dir)
}

func identity(tree, parent string) string {
	return tree + "\n" + parent + "\n"
}

// Record publishes a validated tree and first parent. A root has no parent.
func Record(root, tree, parent string) error {
	return withPending(root, func(dir *os.Root) error {
		return publish(dir, identity(tree, parent))
	})
}

// Stage in the lock directory so a failed write cannot corrupt a pending record.
func publish(dir *os.Root, data string) error {
	const next = lock + "/next"
	if err := dir.WriteFile(next, []byte(data), 0600); err != nil {
		return err
	}
	return dir.Rename(next, pending)
}

// Verify consumes a matching record once and keys the receipt by full commit ID.
// A post-commit failure cannot roll Git back. Merge checks run independently.
func Verify(root string, env []string) error {
	return withPending(root, func(dir *os.Root) error {
		want, err := dir.ReadFile(pending)
		if err != nil {
			return err
		}
		cmd := exec.Command("git", "--no-replace-objects", "show", "-s", "--format=%H %T %P", "HEAD")
		cmd.Dir, cmd.Env = root, env
		out, err := cmd.Output()
		if err != nil {
			return fmt.Errorf("读取提交 HEAD: %w", err)
		}
		id, rest, _ := strings.Cut(strings.TrimSpace(string(out)), " ")
		tree, parents, _ := strings.Cut(rest, " ")
		parent, _, _ := strings.Cut(parents, " ")
		if got := identity(tree, parent); got != string(want) {
			return fmt.Errorf("提交 %s 的树或首父提交不一致，期望 %q，实际 %q", id, want, got)
		}
		return dir.Rename(pending, filepath.Join(receipts, id))
	})
}
