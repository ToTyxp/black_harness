package main

import (
	"bytes"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"bbx-go/internal/check/merge"
	"bbx-go/internal/check/unit"
)

func TestReplayLimits(t *testing.T) {
	w := workspace{out: io.Discard}
	for raw, workers := range map[string]int{"1x4": 1, "2x3": 2, "3x2": 3, "4x2": 4, "6x1": 6, "2x4": 2} {
		t.Setenv(replaySetting, raw)
		h, err := w.replayPlan()
		if err != nil || h.Workers != workers || h.Output != w.out || h.Visit == nil {
			t.Fatal(raw, err, h.Workers)
		}
	}
	for _, raw := range []string{"", "0x1", "6x0", "3x3", "6x2", "7x1", "1x5", "1X1", "4x-2", "-1x2", "9x9", "1x2 ", " 1x2", "011", "1x/", "1x:", "١x٣", "18446744073709551616x2"} {
		t.Setenv(replaySetting, raw)
		if err := w.command([]string{"merge"}); err == nil || !strings.Contains(err.Error(), replaySetting) {
			t.Fatalf("accepted invalid replay budget %q: %v", raw, err)
		}
	}
}

func revisionFor(t *testing.T, w workspace, id, parent string) merge.Revision {
	t.Helper()
	return merge.Revision{ID: id, Tree: gitTest(t, w, "rev-parse", id+"^{tree}"), Parent: parent, Head: id}
}

func TestFrozenReplay(t *testing.T) {
	w := repository(t)
	gitTest(t, w, "rm", "--cached", "-q", suiteManifest)
	old := snapshotWithoutCatalog(t, w)
	pinned := revisionFor(t, w, old, "")
	write(t, w.root, policyFile, "{}")
	moved := snapshot(t, w, "test(plan):更改策略")
	if old == moved {
		t.Fatal("missing movement")
	}
	budget := unit.NewBudget(1, 1)
	var out bytes.Buffer
	if err := w.visitRevision(pinned, &out, budget); err != nil || !strings.Contains(out.String(), "commit "+old+" tree "+pinned.Tree+" parent ") {
		t.Fatalf("frozen pre-catalog policy: %v\n%s", err, out.String())
	}
	if err := w.replay(old); err == nil {
		t.Fatal("ordinary replay must read current policy")
	}
	changed := pinned
	changed.Parent = moved
	if err := w.visitRevision(changed, io.Discard, budget); err == nil || !strings.Contains(err.Error(), "历史任务") {
		t.Fatal(err)
	}
	changed = pinned
	changed.Tree = gitTest(t, w, "rev-parse", moved+"^{tree}")
	if err := w.visitRevision(changed, io.Discard, budget); err == nil || !strings.Contains(err.Error(), "历史任务") {
		t.Fatal(err)
	}
	changed.Tree = "missing-tree"
	if err := w.visitRevision(changed, io.Discard, budget); err == nil || !strings.Contains(err.Error(), "隔离索引") {
		t.Fatal(err)
	}
	if dirs, _ := filepath.Glob(filepath.Join(w.home, "replay-*")); len(dirs) != 0 {
		t.Fatal("leftover jobs", dirs)
	}
	w.home = filepath.Join(w.home, "missing")
	if err := w.visitRevision(pinned, io.Discard, budget); err == nil {
		t.Fatal("missing task root accepted")
	}
}

func snapshotWithoutCatalog(t *testing.T, w workspace) string {
	t.Helper()
	gitTest(t, w, "commit", "-qm", "test(history):登记清单前")
	return gitTest(t, w, "rev-parse", "HEAD")
}

func TestReplayPrivateState(t *testing.T) {
	w := repository(t)
	write(t, w.root, "internal/check/sample/a_test.go", `package sample
import ("os";"testing")
func TestOne(t *testing.T) {
 if Value()!=1{t.Fatal("value")}
 for _,name:=range []string{"BBX_CHECK_REPLAY","GIT_INDEX_FILE"} {
  if _,ok:=os.LookupEnv(name);ok{t.Fatal("unexpected inherited variable",name)}
 }
}
`)
	first := snapshot(t, w, "test(first):受控小包")
	index := filepath.Join(w.root, ".git", "index")
	before, err := os.ReadFile(index)
	if err != nil {
		t.Fatal(err)
	}
	hostile := filepath.Join(w.root, ".git", "unrelated")
	t.Setenv("GIT_INDEX_FILE", hostile)
	t.Setenv(replaySetting, "2x3")
	env := slices.Clone(w.env)
	h, err := w.replayPlan()
	if err != nil {
		t.Fatal(err)
	}
	rev := revisionFor(t, w, first, "")
	var out [2]bytes.Buffer
	errs := make(chan error, 2)
	for i := range out {
		go func() { errs <- h.Visit(rev, &out[i]) }()
	}
	for range out {
		if err := <-errs; err != nil {
			t.Error(err)
		}
	}
	after, err := os.ReadFile(index)
	if err != nil || !bytes.Equal(before, after) || !slices.Equal(env, w.env) {
		t.Fatal("shared state changed", err)
	}
	if _, err := os.Lstat(hostile); !os.IsNotExist(err) {
		t.Fatal("inherited index was touched", err)
	}
	dirs, err := filepath.Glob(filepath.Join(w.home, "unit-*"))
	if err != nil || len(dirs) != 2 {
		t.Fatal(dirs, err)
	}
	for _, dir := range dirs {
		if strings.Contains(out[0].String(), dir) == strings.Contains(out[1].String(), dir) {
			t.Fatal("shared or missing result", dir)
		}
	}
	if jobs, _ := filepath.Glob(filepath.Join(w.home, "replay-*")); len(jobs) != 0 {
		t.Fatal("temporary roots leaked", jobs)
	}
}
