package main

import (
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"bbx-go/internal/check/candidate"
	"bbx-go/internal/check/merge"
	"bbx-go/internal/check/unit"
)

// The replay budget applies to history only. The final candidate and ordinary
// commands keep their independent scheduler. Never forward the override to BBX.
const (
	replaySetting          = "BBX_CHECK_REPLAY"
	defaultReplay          = "6x1"
	maxRevisions           = 6
	maxPackagesPerRevision = 4
	maxReplayPackages      = 8
)

type replayTask struct {
	rev    merge.Revision
	index  string
	budget *unit.Budget
}

func validReplayBudget(jobs, packages int) bool {
	return jobs > 0 && jobs <= maxRevisions && packages > 0 && packages <= maxPackagesPerRevision && jobs*packages <= maxReplayPackages
}

func (w workspace) replayPlan() (merge.History, error) {
	value, ok := os.LookupEnv(replaySetting)
	if !ok {
		value = defaultReplay
	}
	var jobs, packages int
	if len(value) == 3 && value[1] == 'x' {
		jobs, packages = int(value[0])-'0', int(value[2])-'0'
	}
	if !validReplayBudget(jobs, packages) {
		return merge.History{}, fmt.Errorf("%s=%q: 需要 JxP，1≤J≤%d、1≤P≤%d、J×P≤%d", replaySetting, value, maxRevisions, maxPackagesPerRevision, maxReplayPackages)
	}
	budget := unit.NewBudget(jobs*packages, packages)
	return merge.History{Workers: jobs, Output: w.out, Visit: func(rev merge.Revision, out io.Writer) error {
		return w.visitRevision(rev, out, budget)
	}}, nil
}

func (w workspace) visitRevision(rev merge.Revision, out io.Writer, budget *unit.Budget) (err error) {
	dir, err := os.MkdirTemp(w.home, "replay-")
	if err != nil {
		return err
	}
	defer func() { err = errors.Join(err, os.RemoveAll(dir)) }()
	w.out = out
	w.task = &replayTask{rev, filepath.Join(dir, "index"), budget}
	w.env = slices.Clone(w.env)
	for i, entry := range w.env {
		key, _, _ := strings.Cut(entry, "=")
		switch key {
		case "HOME", "TMPDIR":
			w.env[i] = key + "=" + dir
		case "GOPATH":
			w.env[i] = key + "=" + filepath.Join(dir, "go")
		}
	}
	// Only repository commands see the private index. Nested Git fixtures
	// created by a test must keep their own repository and index.
	if _, err := w.git("read-tree", rev.Tree); err != nil {
		return fmt.Errorf("隔离索引 %s: %w", rev.Tree, err)
	}
	return w.replay(rev.ID)
}

func (w workspace) gitEnv() []string {
	if w.task == nil {
		return w.env
	}
	return append(w.env[:len(w.env):len(w.env)], "GIT_INDEX_FILE="+w.task.index)
}

func (w workspace) checkTree(rev string, visit func(dir, tree, parent string) error) error {
	return candidate.Check(w.root, w.indexEnv(), rev, func(dir, tree, parent string) error {
		if task := w.task; task != nil && (rev != task.rev.ID || tree != task.rev.Tree || parent != task.rev.Parent) {
			return fmt.Errorf("历史任务与实际提交不符: %s tree %s parent %s，预期 %s tree %s parent %s", rev, tree, parent, task.rev.ID, task.rev.Tree, task.rev.Parent)
		}
		return visit(dir, tree, parent)
	})
}
