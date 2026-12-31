package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func snapshot(t *testing.T, w workspace, title string) string {
	t.Helper()
	gitTest(t, w, "add", "--all")
	gitTest(t, w, "commit", "-qm", title)
	return gitTest(t, w, "rev-parse", "HEAD")
}

func TestHistory(t *testing.T) {
	w := repository(t)
	gitTest(t, w, "rm", "-rq", "--cached", ".")
	gitTest(t, w, "add", "docs")
	gitTest(t, w, "commit", "-qm", "docs(test):无代码")
	docs := gitTest(t, w, "rev-parse", "HEAD")
	if err := w.replay(docs); err == nil || !strings.Contains(err.Error(), policyFile) {
		t.Fatalf("missing committed policy: %v", err)
	}
	gitTest(t, w, "add", "go.mod", "internal")
	gitTest(t, w, "commit", "-qm", "feat(test):首个包")
	code := gitTest(t, w, "rev-parse", "HEAD")
	gitTest(t, w, "add", policyFile)
	gitTest(t, w, "commit", "-qm", "feat(test):冻结策略")
	write(t, w.root, policyFile, "{}")
	for _, rev := range []string{docs, code} {
		if err := w.replay(rev); err != nil {
			t.Fatal(rev, err)
		}
	}
	if err := w.replay("does-not-exist"); err == nil {
		t.Fatal("missing revision")
	}
	if err := w.history("does-not-exist"); err == nil {
		t.Fatal("missing history")
	}
	write(t, w.root, "bad.py", "print(1)")
	gitTest(t, w, "add", "bad.py")
	gitTest(t, w, "commit", "-qm", "test(before):违规脚本")
	if err := w.replay("HEAD"); err == nil || !strings.Contains(err.Error(), "bad.py") {
		t.Fatal(err)
	}
	write(t, w.root, "sub/go.mod", "module sub")
	gitTest(t, w, "add", "sub")
	gitTest(t, w, "commit", "-qm", "test(before):嵌套模块")
	if err := w.replay("HEAD"); err == nil || !strings.Contains(err.Error(), "go.mod") {
		t.Fatal(err)
	}
	if err := os.Remove(filepath.Join(w.root, policyFile)); err != nil {
		t.Fatal(err)
	}
	if err := w.replay(docs); err != nil {
		t.Fatal(err)
	}
}

func TestMergedCatalogRemainsRequired(t *testing.T) {
	w := repository(t)
	gitTest(t, w, "rm", "-q", "--cached", "tests/suites.json")
	gitTest(t, w, "commit", "-qm", "feat(test):登记之前")
	gitTest(t, w, "switch", "-qc", "catalog")
	snapshot(t, w, "feat(test):登记清单")
	gitTest(t, w, "switch", "-q", "main")
	gitTest(t, w, "merge", "--no-ff", "-s", "ours", "-qm", "test(merge):合并漏清单", "catalog")
	if err := w.replay("HEAD"); err == nil || !strings.Contains(err.Error(), "suites.json") {
		t.Fatal(err)
	}
}

func TestMergeRejectsRepairedHistory(t *testing.T) {
	w := repository(t)
	base := snapshot(t, w, "feat(sample):正常提交")
	if err := w.command([]string{"merge", base}); err == nil || !strings.Contains(err.Error(), "integration") {
		t.Fatal(err)
	}
	write(t, w.root, "script.py", "pass")
	snapshot(t, w, "test(sample):中间错误")
	gitTest(t, w, "rm", "-q", "script.py")
	snapshot(t, w, "fix(sample):删除脚本")
	if err := w.command([]string{"merge"}); err == nil || !strings.Contains(err.Error(), "script.py") {
		t.Fatal(err)
	}
	write(t, w.root, "docs/log.md", "example")
	snapshot(t, w, "bad")
	if err := w.replay("HEAD"); err == nil || !strings.Contains(err.Error(), "标题") {
		t.Fatal(err)
	}
}

func TestFinalTree(t *testing.T) {
	w, _ := testWorkspace(t)
	write(t, w.root, "tests/integration/x_test.go", `package integration
import (
 "testing"
 "bbx-go/internal/check/sample"
)
func TestContract(t *testing.T){ if got:=sample.Value();got!=1{t.Fatal(got)} }
`)
	if err := w.full(w.root, []string{"integration"}); err != nil {
		t.Fatal(err)
	}
	write(t, w.root, "internal/check/sample/a.go", "package sample\nfunc Value() int {return 2}")
	if err := w.full(w.root, nil); err == nil || !strings.Contains(err.Error(), "unit") {
		t.Fatal(err)
	}
	write(t, w.root, "internal/check/sample/extra_windows.go", "package sample\nfunc Extra() int {return 2}")
	if err := w.full(w.root, nil); err == nil || !strings.Contains(err.Error(), "extra_windows.go") {
		t.Fatal(err)
	}
	write(t, w.root, "invalid.py", "pass")
	if err := w.full(w.root, nil); err == nil || !strings.Contains(err.Error(), "invalid.py") {
		t.Fatal(err)
	}
}
