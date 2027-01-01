package main

import (
	"bytes"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"

	"bbx-go/internal/check/affected"
	"bbx-go/internal/check/catalog"
	"bbx-go/internal/check/inventory"
	"bbx-go/internal/check/receipt"
)

func (w workspace) git(args ...string) ([]byte, error) {
	cmd := exec.Command("git", append([]string{"--no-replace-objects"}, args...)...)
	cmd.Dir = w.root
	cmd.Env = w.gitEnv()
	return cmd.Output()
}

func (w workspace) indexEnv() []string {
	if w.task != nil {
		return w.gitEnv()
	}
	if index := os.Getenv("GIT_INDEX_FILE"); index != "" {
		return append(w.env[:len(w.env):len(w.env)], "GIT_INDEX_FILE="+index)
	}
	return w.env
}

// The first tree supplies the policy. Subsequent commits cannot grant themselves exceptions.
func (w workspace) unchanged(parent string, current []byte) error {
	if parent == "" {
		return nil
	}
	old, err := w.git("show", parent+":"+policyFile)
	if err != nil {
		return fmt.Errorf("父提交 %s 的 %s: %w", parent, policyFile, err)
	}
	if !bytes.Equal(old, current) {
		return fmt.Errorf("%s 与既有策略不同，策略变更需独立审批", policyFile)
	}
	return nil
}

func (w workspace) delta(dir, tree, parent string) error {
	packages, err := inventory.List(dir, w.env)
	if err != nil {
		return err
	}
	return w.changed(dir, tree, parent, packages)
}

func (w workspace) changed(dir, tree, parent string, packages []inventory.Package) error {
	selected, err := affected.Select(w.root, w.gitEnv(), parent, tree, packages)
	if err != nil {
		return err
	}
	if len(selected) == 0 {
		fmt.Fprintln(w.out, "unit N/A 无受影响包")
		return nil
	}
	return w.measure(dir, selected)
}

func (w workspace) commit(rev string) error {
	return w.checkIndex(rev, false)
}

func (w workspace) checkIndex(rev string, record bool) error {
	var checkedTree, checkedParent string
	err := w.checkTree(rev, func(dir, tree, parent string) error {
		checkedTree, checkedParent = tree, parent
		fmt.Fprintf(w.out, "commit %s tree %s parent %s\n", rev, tree, parent)
		policy, err := os.ReadFile(filepath.Join(dir, policyFile))
		if err != nil {
			return err
		}
		if err := w.unchanged(parent, policy); err != nil {
			return err
		}
		if err := w.static(dir, policy, catalog.Check); err != nil {
			return err
		}
		if err := w.transitions(dir, rev, parent); err != nil {
			return err
		}
		return w.delta(dir, tree, parent)
	})
	if err == nil && record {
		return receipt.Record(w.root, checkedTree, checkedParent)
	}
	return err
}
