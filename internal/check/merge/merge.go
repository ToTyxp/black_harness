// Package merge replays committed history before validating the final tree.
package merge

import (
	"errors"
	"fmt"
	"os/exec"
	"strings"
)

type repository struct {
	root string
	env  []string
}

type revisions struct {
	base string
	head string
}

// Check treats base as an already accepted target, or checks all history if it
// is empty. The final check runs once, after every visit and the output flush.
func Check(root string, env []string, base string, history History, final func(rev string) error) error {
	if history.Workers <= 0 || history.Output == nil || history.Visit == nil || final == nil {
		return errors.New("历史复验需要正数并发量、输出和完整的验收回调")
	}
	repo := repository{root, env}
	before, err := repo.snapshot(base)
	if err != nil {
		return err
	}
	// Inspect the worktree only after every visitor has released its scratch tree.
	if err := errors.Join(repo.replay(before, history), repo.recheck(base, before)); err != nil {
		return err
	}
	if err = final(before.head); err != nil {
		err = fmt.Errorf("最终候选 %s 验收失败: %w", before.head, err)
	}
	return errors.Join(err, repo.recheck(base, before))
}

func (repo repository) recheck(base string, before revisions) error {
	after, err := repo.snapshot(base)
	if err != nil {
		return err
	}
	if before != after {
		return fmt.Errorf("验收期间目标或候选变化: %s..%s → %s..%s",
			before.base, before.head, after.base, after.head)
	}
	return nil
}

func (repo repository) snapshot(base string) (revisions, error) {
	for _, rule := range []struct {
		args []string
		want string
		why  string
	}{
		{[]string{"rev-parse", "--show-prefix"}, "", "请在仓库根目录验收"},
		{[]string{"rev-parse", "--is-shallow-repository"}, "false", "浅克隆缺少完整历史"},
		{[]string{"rev-parse", "--revs-only", "--end-of-options", "MERGE_HEAD"}, "", "合并尚未提交"},
		{[]string{"status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none"}, "", "索引或工作区不干净"},
	} {
		got, err := repo.git(rule.args...)
		if err != nil {
			return revisions{}, err
		}
		if got != rule.want {
			return revisions{}, fmt.Errorf("%s: %q", rule.why, got)
		}
	}
	head, err := repo.resolve("HEAD")
	if err != nil {
		return revisions{}, err
	}
	if base != "" {
		base, err = repo.resolve(base)
		if err != nil {
			return revisions{}, err
		}
	}
	return revisions{base, head}, nil
}

func (repo repository) resolve(ref string) (string, error) {
	return repo.git("rev-parse", "--verify", "--end-of-options", ref+"^{commit}")
}

func (repo repository) replay(revs revisions, history History) error {
	args := []string{"rev-list", "--reverse", "--topo-order", "--boundary", "--no-commit-header", "--format=%m%H%x09%T%x09%P", revs.head}
	if revs.base != "" {
		if _, err := repo.git("merge-base", "--is-ancestor", revs.base, revs.head); err != nil {
			return fmt.Errorf("无法确认候选已包含目标: %w", err)
		}
		args = append(args, "^"+revs.base)
	}
	list, err := repo.git(append(args, "--")...)
	if err != nil {
		return err
	}
	tasks, err := revs.plan(list)
	if err != nil {
		return err
	}
	return history.run(tasks)
}

func (repo repository) git(args ...string) (string, error) {
	cmd := exec.Command("git", append([]string{"--no-optional-locks", "--no-replace-objects"}, args...)...)
	cmd.Dir = repo.root
	cmd.Env = append([]string{}, repo.env...)
	var diagnostics strings.Builder
	cmd.Stderr = &diagnostics
	out, err := cmd.Output()
	if err != nil {
		return "", fmt.Errorf("git %s: %w %s", strings.Join(args, " "), err, diagnostics.String())
	}
	return strings.TrimSuffix(string(out), "\n"), nil
}
