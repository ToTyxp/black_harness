package main

import (
	"fmt"
	"strings"

	"bbx-go/internal/check/candidate"
	"bbx-go/internal/check/catalog"
	"bbx-go/internal/check/inventory"
	"bbx-go/internal/check/merge"
	"bbx-go/internal/check/receipt"
	"bbx-go/internal/check/source"
)

// Replay even commits created before the first checker. Once the catalog has
// appeared, deleting it cannot restore the pre-catalog rules.
func (w workspace) replay(ref string) error {
	b, err := w.git("show", "-s", "--format=%H%n%s", "--end-of-options", ref, "--")
	if err != nil {
		return fmt.Errorf("提交 %q: %w", ref, err)
	}
	rev, title, _ := strings.Cut(string(b), "\n")
	if err := receipt.Title(strings.TrimSpace(title)); err != nil {
		return err
	}
	return w.history(rev)
}

func (w workspace) history(rev string) error {
	first, err := w.git("log", "-1", "--full-history", "--format=%H", rev, "--", "tests/suites.json")
	if err != nil {
		return err
	}
	if len(first) > 0 {
		return w.commit(rev)
	}
	// Older trees have no policy or only a subset. Ignore working tree changes.
	head := "HEAD"
	if w.task != nil {
		head = w.task.rev.Head
	}
	policy, err := w.git("show", head+":"+policyFile)
	if err != nil {
		return fmt.Errorf("%s:%s: %w", head, policyFile, err)
	}
	return w.checkTree(rev, func(dir, tree, parent string) error {
		fmt.Fprintf(w.out, "commit %s tree %s parent %s (登记清单前)\n", rev, tree, parent)
		packages, err := inventory.List(dir, w.env)
		if err != nil {
			return err
		}
		if len(packages) == 0 {
			fmt.Fprintln(w.out, "unit N/A 无 Go 源文件")
			return source.Check(dir, policy)
		}
		if err := w.static(dir, policy, nil); err != nil {
			return err
		}
		return w.changed(dir, tree, parent, packages)
	})
}

func finalLayers() []string { return []string{"integration", "system", "race"} }

func (w workspace) merge(base string) error {
	history, err := w.replayPlan()
	if err != nil {
		return err
	}
	return merge.Check(w.root, w.env, base, history, func(rev string) error {
		return candidate.Check(w.root, w.env, rev, func(dir, tree, parent string) error {
			fmt.Fprintf(w.out, "final %s tree %s parent %s\n", rev, tree, parent)
			return w.full(dir, finalLayers(), catalog.CheckMerge)
		})
	})
}

func (w workspace) full(dir string, levels []string, checkCatalog func(string) error) error {
	if err := w.inspect(dir, checkCatalog); err != nil {
		return err
	}
	packages, err := inventory.List(dir, w.env)
	if err != nil {
		return err
	}
	if err := w.measure(dir, packages); err != nil {
		return err
	}
	for _, name := range levels {
		if err := w.layer(name, dir, layers[name]); err != nil {
			return err
		}
	}
	return nil
}
