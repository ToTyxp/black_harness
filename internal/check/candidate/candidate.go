// Package candidate reconstructs the exact Git tree being checked, independently
// of working-copy edits and checkout filters.
package candidate

import (
	"bytes"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
)

type repository struct {
	root string
	env  []string
}

type snapshot struct {
	commit, tree, parent string
}

// Check passes an isolated tree, its ID and the first parent commit ID to visit.
// An empty rev selects the effective index, whose parent is the current HEAD.
// A root commit has no parent. The directory is valid only during the call.
func Check(root string, env []string, rev string, visit func(dir, tree, parent string) error) (err error) {
	scratch, err := os.MkdirTemp(filepath.Join(root, ".git"), "bbx-candidate-")
	if err != nil {
		return err
	}
	defer func() { err = errors.Join(err, os.RemoveAll(scratch)) }()

	repo := repository{root, env}
	before, err := repo.resolve(rev, filepath.Join(scratch, "before"))
	if err != nil {
		return err
	}
	dir := filepath.Join(scratch, "tree")
	if err := repo.extract(before.tree, dir); err != nil {
		return err
	}
	if err := visit(dir, before.tree, before.parent); err != nil {
		return err
	}
	after, err := repo.resolve(rev, filepath.Join(scratch, "after"))
	if err != nil {
		return err
	}
	if before != after {
		return fmt.Errorf("Git 候选或父提交在验证期间变化：%+v → %+v", before, after)
	}
	return nil
}

func (r repository) git(args ...string) (string, error) {
	cmd := exec.Command("git", append([]string{"--no-optional-locks", "--no-replace-objects"}, args...)...)
	cmd.Dir, cmd.Env = r.root, r.env
	var diagnostics bytes.Buffer
	cmd.Stderr = &diagnostics
	out, err := cmd.Output()
	if err != nil {
		return "", fmt.Errorf("git %s: %w: %s", args[0], err, strings.TrimSpace(diagnostics.String()))
	}
	return string(out), nil
}

func (r repository) resolve(rev, index string) (snapshot, error) {
	if rev != "" {
		id, err := r.git("rev-parse", "--verify", "--end-of-options", rev+"^{commit}")
		if err != nil {
			return snapshot{}, err
		}
		return r.committed(strings.TrimSuffix(id, "\n"))
	}
	// write-tree can refresh the index's cache-tree extension. Work on a
	// private copy even when Git supplied an alternate index to a hook.
	name, err := r.git("rev-parse", "--path-format=absolute", "--git-path", "index")
	if err != nil {
		return snapshot{}, err
	}
	if err := copyIndex(strings.TrimSuffix(name, "\n"), index); err != nil {
		return snapshot{}, err
	}
	r.env = append(append([]string{}, r.env...), "GIT_INDEX_FILE="+index)
	tree, err := r.git("write-tree")
	if err != nil {
		return snapshot{}, err
	}
	head, err := r.git("rev-parse", "--verify", "--quiet", "HEAD^{commit}")
	if isUnbornHead(err) {
		err = nil
	}
	return snapshot{tree: strings.TrimSuffix(tree, "\n"), parent: strings.TrimSuffix(head, "\n")}, err
}

func isUnbornHead(err error) bool {
	var status *exec.ExitError
	return errors.As(err, &status) && status.ExitCode() == 1
}

func copyIndex(name, dst string) error {
	data, err := os.ReadFile(name)
	if errors.Is(err, os.ErrNotExist) {
		return nil // Git represents an initial empty index by its absence.
	}
	if err != nil {
		return err
	}
	return os.WriteFile(dst, data, 0600)
}

func (r repository) committed(id string) (snapshot, error) {
	data, err := r.git("show", "--no-patch", "--no-show-signature", "--format=%T%x20%P", id, "--")
	if err != nil {
		return snapshot{}, err
	}
	tree, parents, _ := strings.Cut(strings.TrimSuffix(data, "\n"), " ")
	parent, _, _ := strings.Cut(parents, " ")
	return snapshot{id, tree, parent}, nil
}

// archive can omit export-ignore paths, and checkout-index can rewrite bytes.
// Read each blob as stored instead. Never create symlinks or follow gitlinks.
func (r repository) extract(tree, dir string) error {
	records, err := r.git("ls-tree", "-rz", "--full-tree", tree)
	if err != nil {
		return err
	}
	if err := os.Mkdir(dir, 0700); err != nil {
		return err
	}
	for record := range strings.SplitSeq(strings.TrimSuffix(records, "\x00"), "\x00") {
		if record != "" {
			if err := r.extractFile(record, dir); err != nil {
				return err
			}
		}
	}
	return nil
}

func (r repository) extractFile(record, dir string) error {
	meta, name, _ := strings.Cut(record, "\t")
	fields := strings.Fields(meta)
	if len(fields) != 3 || fields[1] != "blob" || !validPath(name) {
		return fmt.Errorf("非法 Git 树条目 %q", record)
	}
	var mode os.FileMode
	switch fields[0] {
	case "100644":
		mode = 0644
	case "100755":
		mode = 0755
	default:
		return fmt.Errorf("不支持的 Git 文件模式 %s：%q", fields[0], name)
	}
	data, err := r.git("cat-file", "blob", fields[2])
	if err != nil {
		return fmt.Errorf("%q: %w", name, err)
	}
	path := filepath.Join(dir, name)
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		return err
	}
	// O_EXCL rejects names colliding on a case-insensitive filesystem.
	file, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, mode)
	if err != nil {
		return err
	}
	_, err = file.WriteString(data)
	return errors.Join(err, file.Close())
}

func validPath(name string) bool {
	first, _, _ := strings.Cut(name, "/")
	return filepath.IsLocal(name) && filepath.Clean(name) == name && !strings.EqualFold(first, ".git")
}
