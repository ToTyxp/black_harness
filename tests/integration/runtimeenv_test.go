package integration

import (
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"bbx-go/contracts/primitives/runtimeenv"
)

// Let Git create a real linked worktree and compare its public common-dir
// result to the side-effect-free pointer reader, from a nested path.
func TestRuntimeEnvGitWorktree(t *testing.T) {
	root := t.TempDir()
	main := filepath.Join(root, "main checkout")
	linked := filepath.Join(root, "linked checkout")
	env := runtimeenv.CleanGitEnv(map[string]string{"HOME": root, "TMPDIR": root, "PATH": os.Getenv("PATH"), "GIT_DIR": filepath.Join(root, "wrong")})
	git := func(dir string, args ...string) string {
		t.Helper()
		cmd := exec.Command("git", args...)
		cmd.Dir = dir
		cmd.Env = []string{"GIT_CONFIG_NOSYSTEM=1"}
		for k, v := range env {
			cmd.Env = append(cmd.Env, k+"="+v)
		}
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
		return strings.TrimSpace(string(out))
	}
	git(root, "init", "-q", main)
	git(main, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-q", "--allow-empty", "-m", "base")
	git(main, "worktree", "add", "-q", "--detach", linked)
	src := filepath.Join(linked, "src")
	if err := os.Mkdir(src, 0700); err != nil {
		t.Fatal(err)
	}
	common := git(src, "rev-parse", "--path-format=absolute", "--git-common-dir")
	got, err := runtimeenv.ResolvePrimaryWorktree(src)
	if err != nil || got != main || filepath.Join(got, ".git") != common {
		t.Fatalf("worktree %q, git reports %q, err %v", got, common, err)
	}
}
