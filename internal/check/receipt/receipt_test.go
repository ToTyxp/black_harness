package receipt

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func TestTitle(t *testing.T) {
	for _, message := range []string{
		"fix(git):校验回执", "feat(bbx-check):验证 Go CLI 结果\r\n\r\n正文",
		"docs(迁移):冻结原版基线和迁移边界", "test(cmd/cli):增加 2 个样本",
	} {
		if err := Title(message); err != nil {
			t.Errorf("%q: %v", message, err)
		}
	}
	for _, message := range []string{
		"", "fix:无范围", "fix():空范围", "(git):缺类型", "fix(g it):空格",
		"fix(git)：全角冒号", "fix(git): 空格", "fix(git):", "fix(git):English\n\n正文",
		"fix(中文):no Chinese summary", "fix(git):中\x00文", "\nfeat(git):次行",
	} {
		if err := Title(message); err == nil || !strings.Contains(err.Error(), "标题") {
			t.Errorf("missing title diagnostic for %q: %v", message, err)
		}
	}
}

func TestMessage(t *testing.T) {
	path := filepath.Join(t.TempDir(), "COMMIT_EDITMSG")
	if err := Message(path); !errors.Is(err, os.ErrNotExist) || !strings.Contains(err.Error(), "标题") {
		t.Fatalf("missing message: %v", err)
	}
	for _, tc := range []struct {
		text string
		ok   bool
	}{
		{"fix(git):核对标题\n\n# ignored", true},
		{"bad\n\n修复", false},
	} {
		if err := os.WriteFile(path, []byte(tc.text), 0600); err != nil {
			t.Fatal(err)
		}
		if err := Message(path); (err == nil) != tc.ok {
			t.Errorf("%q: %v", tc.text, err)
		}
	}
}

func TestGitReceipt(t *testing.T) {
	root := t.TempDir()
	env := []string{"HOME=" + root, "PATH=" + os.Getenv("PATH"), "GIT_CONFIG_NOSYSTEM=1"}
	git := func(args ...string) string {
		t.Helper()
		cmd := exec.Command("git", args...)
		cmd.Dir, cmd.Env = root, env
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("git %v: %v: %s", args, err, out)
		}
		return strings.TrimSpace(string(out))
	}
	git("init", "-q", "-b", "main")
	git("config", "user.name", "test")
	git("config", "user.email", "test@example.invalid")
	metadata := filepath.Join(root, ".git", "bbx")
	read := func(parts ...string) string {
		t.Helper()
		data, err := os.ReadFile(filepath.Join(metadata, filepath.Join(parts...)))
		if err != nil {
			t.Fatal(err)
		}
		return string(data)
	}
	record := func(tree, parent string) {
		t.Helper()
		if err := Record(root, tree, parent); err != nil {
			t.Fatal(err)
		}
		if got := read("pending"); got != tree+"\n"+parent+"\n" {
			t.Fatalf("pending: %q", got)
		}
	}
	verify := func(id, tree, parent string) {
		t.Helper()
		if err := Verify(root, env); err != nil {
			t.Fatal(err)
		}
		if got := read("receipts", id); got != tree+"\n"+parent+"\n" {
			t.Fatalf("receipt %s: %q", id, got)
		}
		if err := Verify(root, env); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("consumed pending twice: %v", err)
		}
	}
	empty := git("write-tree")
	record(empty, "")
	if err := Verify(root, env); err == nil || !strings.Contains(err.Error(), "HEAD") {
		t.Fatalf("unborn HEAD: %v", err)
	}
	git("commit", "-q", "--allow-empty", "-m", "chore(git):初始化")
	first := git("rev-parse", "HEAD")
	verify(first, empty, "")
	if err := os.WriteFile(filepath.Join(root, "f"), []byte("changed"), 0600); err != nil {
		t.Fatal(err)
	}
	git("add", "f")
	tree := git("write-tree")
	record(empty, first)
	git("commit", "-q", "-m", "feat(git):修改文件")
	second := git("rev-parse", "HEAD")
	for _, tc := range []struct{ tree, parent string }{{empty, first}, {tree, ""}} {
		record(tc.tree, tc.parent)
		if err := Verify(root, env); err == nil || !strings.Contains(err.Error(), second) {
			t.Fatalf("expected tree or parent mismatch for %s: %v", second, err)
		}
		if got := read("pending"); got != tc.tree+"\n"+tc.parent+"\n" {
			t.Fatalf("mismatch lost pending record: %q", got)
		}
		if _, err := os.Stat(filepath.Join(metadata, "receipts", second)); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("mismatch published a receipt: %v", err)
		}
	}
	record(tree, first)
	verify(second, tree, first)
	git("switch", "-q", "-c", "topic", first)
	git("commit", "-q", "--allow-empty", "-m", "test(git):分支")
	git("switch", "-q", "main")
	record(tree, second)
	git("merge", "-q", "--no-ff", "-m", "chore(git):合流", "topic")
	merged := git("rev-parse", "HEAD")
	verify(merged, tree, second)
}

func TestStorageFailures(t *testing.T) {
	root := t.TempDir()
	if err := Record(root, "tree", ""); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("non-repository: %v", err)
	}
	gitDir := filepath.Join(root, ".git")
	if err := os.Mkdir(gitDir, 0700); err != nil {
		t.Fatal(err)
	}
	dir, err := os.OpenRoot(gitDir)
	if err != nil {
		t.Fatal(err)
	}
	defer dir.Close()
	if err := dir.WriteFile("bbx", nil, 0600); err != nil {
		t.Fatal(err)
	}
	if err := Record(root, "tree", ""); err == nil {
		t.Fatal("cannot create receipt directory")
	}
	if err := dir.Remove("bbx"); err != nil {
		t.Fatal(err)
	}
	if err := dir.MkdirAll("bbx/pending.lock", 0700); err != nil {
		t.Fatal(err)
	}
	if err := Record(root, "tree", ""); !errors.Is(err, os.ErrExist) {
		t.Fatalf("concurrent publisher: %v", err)
	}
	if err := dir.Mkdir("bbx/pending.lock/next", 0700); err != nil {
		t.Fatal(err)
	}
	if err := publish(dir, "blocked"); err == nil {
		t.Fatal("published despite failed write")
	}
}
