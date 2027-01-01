package integration_test

import (
	"bytes"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"sync"
	"testing"

	"bbx-go/internal/check/affected"
	"bbx-go/internal/check/candidate"
	"bbx-go/internal/check/inventory"
)

func replayRootBytes(t *testing.T, root string) map[string][]byte {
	t.Helper()
	files := make(map[string][]byte)
	err := filepath.WalkDir(root, func(path string, entry fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if path == filepath.Join(root, ".git") {
			return filepath.SkipDir
		}
		if !entry.IsDir() {
			files[path], err = os.ReadFile(path)
		}
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
	files["index"], err = os.ReadFile(filepath.Join(root, ".git", "index"))
	if err != nil {
		t.Fatal(err)
	}
	return files
}

func TestConcurrentAffectedTrees(t *testing.T) {
	r := newRepo(t)
	const (
		src     = "internal/check/sample/value.go"
		changed = "package sample\nfunc Value(value int) int { return value }\n"
		prefix  = "bbx-go/internal/check/"
	)
	commit := func(parents ...string) string {
		t.Helper()
		r.git(t, "add", "-A")
		args := []string{"-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit-tree", r.git(t, "write-tree"), "-m", "candidate"}
		for _, p := range parents {
			args = append(args, "-p", p)
		}
		return r.git(t, args...)
	}
	r.write(t, "internal/check/client/client.go", "package client\nimport \"bbx-go/internal/check/sample\"\nfunc Run() int { return sample.Value(1) }\n")
	r.write(t, "internal/check/front/front.go", "package front\nimport \"bbx-go/internal/check/client\"\nfunc Run() int { return client.Run() }\n")
	r.write(t, "internal/check/other/other.go", "package other\nfunc Value() int { return 0 }\n")
	r.write(t, "internal/check/gone/gone.go", "package gone\nfunc Value() int { return 1 }\n")
	base := commit()
	// Only the second parent contains the sample change. Comparing against
	// that parent instead of the first would also see the deleted package.
	r.write(t, src, changed)
	side := commit(base)
	r.write(t, src, code)
	r.write(t, "internal/check/sample/value_test.go", strings.Replace(test, "wrong value", "unexpected result", 1))
	tests := commit(base)
	r.git(t, "update-ref", "HEAD", tests)
	r.git(t, "rm", "-q", "internal/check/gone/gone.go")
	removed := commit(tests)
	r.write(t, src, changed)
	merged := commit(removed, side)
	r.write(t, "docs/note.md", "documentation only\n")
	docs := commit(merged)
	r.git(t, "update-ref", "HEAD", docs)
	r.write(t, src, "staged\n")
	r.git(t, "add", src)
	r.write(t, src, "unstaged\n")
	r.write(t, "untracked", "untracked\n")
	before := replayRootBytes(t, r.root)

	abort := errors.New("reject candidate after selection")
	cases := []struct {
		rev, parent, source string
		want                []string
		stop                error
	}{
		{tests, base, code, []string{sample}, nil},
		{removed, tests, code, []string{prefix + "client", prefix + "front", prefix + "other", sample}, abort},
		{merged, removed, changed, []string{prefix + "client", prefix + "front", sample}, nil},
		{docs, merged, changed, nil, nil},
	}
	var ready sync.WaitGroup
	var tasks []func()
	snapshots := make([]string, len(cases))
	for i, tc := range cases {
		tree := r.git(t, "rev-parse", tc.rev+"^{tree}")
		tmp := t.TempDir()
		index := filepath.Join(tmp, "index")
		env := slices.Clone(r.env)
		for k, v := range env {
			if strings.HasPrefix(v, "TMPDIR=") {
				env[k] = "TMPDIR=" + tmp
			}
		}
		env = append(env, "GIT_INDEX_FILE="+index)
		if limit := os.Getenv("GOMAXPROCS"); limit != "" {
			env = append(env, "GOMAXPROCS="+limit)
		}
		// A caller-owned index starts at this task's parent, never its candidate.
		repo{r.root, env}.git(t, "read-tree", tc.parent)
		initial, err := os.ReadFile(index)
		if err != nil {
			t.Fatal(err)
		}
		tasks = append(tasks, func() {
			arrive := sync.OnceFunc(ready.Done)
			defer arrive() // A failed reconstruction must also unblock peers.
			err := candidate.Check(r.root, env, tc.rev, func(dir, got, parent string) error {
				snapshots[i] = dir
				arrive()
				ready.Wait() // All four snapshots must coexist before inspection.
				if dir == r.root || got != tree || parent != tc.parent {
					return fmt.Errorf("wrong candidate %s %s %s", dir, got, parent)
				}
				data, err := os.ReadFile(filepath.Join(dir, src))
				if err != nil || string(data) != tc.source {
					return fmt.Errorf("wrong source %q, %v", data, err)
				}
				packages, err := inventory.List(dir, env)
				if err != nil {
					return err
				}
				selected, err := affected.Select(r.root, env, parent, got, packages)
				if err != nil {
					return err
				}
				var paths []string
				for _, p := range selected {
					paths = append(paths, p.Path)
				}
				slices.Sort(paths)
				t.Logf("commit=%s parent=%s tree=%s packages=%v", tc.rev, parent, got, paths)
				if !slices.Equal(paths, tc.want) {
					return fmt.Errorf("selected %v, want %v", paths, tc.want)
				}
				return tc.stop
			})
			if !errors.Is(err, tc.stop) {
				t.Errorf("%s: got %v, want %v", tc.rev, err, tc.stop)
			}
			if now, err := os.ReadFile(index); err != nil || !bytes.Equal(initial, now) {
				t.Errorf("%s: private index changed: %v", tc.rev, err)
			}
			if entries, err := os.ReadDir(tmp); err != nil || len(entries) != 1 || entries[0].Name() != "index" {
				t.Errorf("%s: unexpected task files %v (%v)", tc.rev, entries, err)
			}
		})
	}
	var running sync.WaitGroup
	ready.Add(len(tasks))
	for _, task := range tasks {
		running.Go(task)
	}
	running.Wait()
	for i, dir := range snapshots {
		if _, err := os.Stat(dir); dir == "" || slices.Contains(snapshots[:i], dir) || !os.IsNotExist(err) {
			t.Errorf("missing, shared or retained candidate directory %q (%v)", dir, err)
		}
	}
	if !reflect.DeepEqual(before, replayRootBytes(t, r.root)) {
		t.Fatal("working files or real index changed")
	}
}
