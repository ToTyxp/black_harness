// Package candidate reconstructs the exact Git tree being checked, independently
// of working-copy edits and checkout filters.
package candidate

import (
	"bufio"
	"bytes"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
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

func (r repository) command(args ...string) *exec.Cmd {
	cmd := exec.Command("git", append([]string{"--no-optional-locks", "--no-replace-objects"}, args...)...)
	cmd.Dir, cmd.Env = r.root, r.env
	return cmd
}

func (r repository) git(args ...string) (string, error) {
	cmd := r.command(args...)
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
// Request raw objects by ID. Only metadata and the list of IDs are buffered.
func (r repository) extract(tree, dir string) error {
	records, err := r.git("ls-tree", "-rz", "--full-tree", tree)
	if err != nil {
		return err
	}
	if err := os.Mkdir(dir, 0700); err != nil {
		return err
	}
	var blobs []blob
	var requests strings.Builder
	for record := range strings.SplitSeq(strings.TrimSuffix(records, "\x00"), "\x00") {
		if record == "" {
			continue
		}
		b, err := parseBlob(record)
		if err != nil {
			return err
		}
		blobs = append(blobs, b)
		requests.WriteString(b.oid)
		requests.WriteByte('\n')
	}
	if len(blobs) == 0 {
		return nil
	}
	cmd := r.command("cat-file", "--batch")
	cmd.Stdin = strings.NewReader(requests.String())
	return extractBatch(cmd, blobs, dir)
}

type blob struct {
	oid, name string
	mode      os.FileMode
}

func parseBlob(record string) (blob, error) {
	meta, name, _ := strings.Cut(record, "\t")
	fields := strings.Fields(meta)
	if len(fields) != 3 || fields[1] != "blob" || !validPath(name) {
		return blob{}, fmt.Errorf("非法 Git 树条目 %q", record)
	}
	var mode os.FileMode
	switch fields[0] {
	case "100644":
		mode = 0644
	case "100755":
		mode = 0755
	default:
		return blob{}, fmt.Errorf("不支持的 Git 文件模式 %s：%q", fields[0], name)
	}
	return blob{fields[2], name, mode}, nil
}

func extractBatch(cmd *exec.Cmd, blobs []blob, dir string) error {
	var diagnostics bytes.Buffer
	cmd.Stderr = &diagnostics
	out, err := cmd.StdoutPipe()
	if err != nil {
		return err
	}
	if err := cmd.Start(); err != nil {
		return fmt.Errorf("git cat-file: %w", err)
	}
	reader := bufio.NewReader(out)
	err = readBatch(reader, blobs, dir)
	// On early failure, close the reader before waiting so the child cannot
	// block on unread output. Always reap it, even when a destination failed.
	out.Close()
	if waitErr := cmd.Wait(); waitErr != nil {
		return errors.Join(err, fmt.Errorf("git cat-file: %w: %s", waitErr, strings.TrimSpace(diagnostics.String())))
	}
	return err
}

func readBatch(reader *bufio.Reader, blobs []blob, dir string) error {
	for _, b := range blobs {
		if err := b.write(reader, dir); err != nil {
			return fmt.Errorf("git cat-file %q: %w", b.name, err)
		}
	}
	if _, err := reader.ReadByte(); err != io.EOF {
		return errors.New("git cat-file 未按预期结束")
	}
	return nil
}

// Each response is an ASCII header, exactly size arbitrary bytes and one LF.
// A missing object reports "<oid> missing" even when Git exits successfully.
func (b blob) write(reader *bufio.Reader, dir string) error {
	header, err := reader.ReadSlice('\n')
	if err != nil {
		return fmt.Errorf("未读到完整的 Git 对象头：%w", err)
	}
	fields := bytes.Fields(header)
	if len(fields) != 3 || string(fields[0]) != b.oid || string(fields[1]) != "blob" {
		return fmt.Errorf("Git 对象不匹配，期望 %s blob，收到 %q", b.oid, header)
	}
	size, err := strconv.ParseInt(string(fields[2]), 10, 64)
	if err != nil || size < 0 {
		return fmt.Errorf("非法 Git 对象长度 %q", fields[2])
	}
	path := filepath.Join(dir, b.name)
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		return err
	}
	// O_EXCL rejects names colliding on a case-insensitive filesystem.
	file, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, b.mode)
	if err != nil {
		return err
	}
	_, err = io.CopyN(file, reader, size)
	if err = errors.Join(err, file.Close()); err != nil {
		return err
	}
	if end, err := reader.ReadByte(); err != nil || end != '\n' {
		return errors.New("Git 对象缺少结束换行")
	}
	return nil
}

func validPath(name string) bool {
	first, _, _ := strings.Cut(name, "/")
	return filepath.IsLocal(name) && filepath.Clean(name) == name && !strings.EqualFold(first, ".git")
}
