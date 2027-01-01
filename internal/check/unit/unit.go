// Package unit runs the inventoried packages with independent test evidence.
package unit

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync"

	"bbx-go/internal/check/coverage"
	"bbx-go/internal/check/inventory"
	"bbx-go/internal/check/report"
)

// Budget bounds package measurements across concurrent commits in one check.
type Budget struct {
	total     chan struct{}
	perCommit int
	suiteLock sync.Mutex
}

// NewBudget uses the positive limits selected by the caller.
func NewBudget(total, perCommit int) *Budget {
	return &Budget{total: make(chan struct{}, total), perCommit: perCommit}
}

// Run checks one candidate with an independent budget.
func Run(root string, env []string, dir string, packages []inventory.Package, output io.Writer) error {
	n := runtime.GOMAXPROCS(0)
	return NewBudget(n, n).Run(root, env, dir, packages, output)
}

// Run requires absolute paths to the candidate root and a fresh evidence
// directory. It forwards raw go test events even for unsuccessful packages.
func (b *Budget) Run(root string, env []string, dir string, packages []inventory.Package, output io.Writer) error {
	if len(packages) == 0 {
		return errors.New("unit: empty package inventory")
	}
	// Each worker owns exactly one result slot. Only the caller writes output.
	type result struct {
		events bytes.Buffer
		err    error
	}
	results := make([]result, len(packages))
	slots := make(chan struct{}, b.perCommit)
	var workers sync.WaitGroup
	for i, pkg := range packages {
		slots <- struct{}{}
		workers.Go(func() {
			// A queued process suite must leave the shared capacity available
			// to unrelated packages in other commits.
			if needsProcessLock(pkg.Path) {
				b.suiteLock.Lock()
				defer b.suiteLock.Unlock()
			}
			b.total <- struct{}{}
			dest := filepath.Join(dir, url.PathEscape(pkg.Path))
			// Exclusive creation prevents a stale profile from satisfying this run.
			err := os.Mkdir(dest, 0700)
			if err == nil {
				err = runPackage(root, env, dest, pkg, &results[i].events)
			}
			results[i].err = err
			<-b.total
			<-slots
		})
	}
	workers.Wait()
	var failures []error
	for i, pkg := range packages {
		_, writeErr := results[i].events.WriteTo(output)
		err := errors.Join(results[i].err, writeErr)
		if err != nil {
			failures = append(failures, fmt.Errorf("unit %s: %w", pkg.Path, err))
		}
	}
	return errors.Join(failures...)
}

// These two process suites timed out during concurrent launches. Only
// their measurements exclude one another within a single budget.
func needsProcessLock(path string) bool {
	return path == "bbx-go/assembly/release" || path == "bbx-go/boxes/codex_runner/daemon"
}

func isDeclarationOnly(pkg inventory.Package) bool {
	return len(pkg.Files) == 0 && len(pkg.Declarations) > 0
}

func runPackage(root string, env []string, dest string, pkg inventory.Package, output io.Writer) (err error) {
	work, err := os.MkdirTemp(dest, "work-")
	if err != nil {
		return err
	}
	defer func() { err = errors.Join(err, os.RemoveAll(work)) }()
	// Preserve the shared Go build cache but keep HOME and temporary paths private.
	env = append(env[:len(env):len(env)], "HOME="+work, "TMPDIR="+work)
	if len(pkg.Declarations) != 0 {
		note := "N/A: declarations without countable statements\n" + strings.Join(pkg.Declarations, "\n") + "\n"
		if err := os.WriteFile(filepath.Join(dest, "declarations.txt"), []byte(note), 0600); err != nil {
			return err
		}
	}
	if len(pkg.Tests) == 0 {
		if !isDeclarationOnly(pkg) {
			return errors.New("no unit test files")
		}
		// Type-check pure declarations without claiming unit coverage for them.
		cmd := exec.Command("go", "build", "-o", os.DevNull, pkg.Path)
		cmd.Dir, cmd.Env = root, env
		if log, err := cmd.CombinedOutput(); err != nil {
			return fmt.Errorf("go build: %w\n%s", err, log)
		}
		return nil
	}

	profile := filepath.Join(dest, "unit.cover")
	cmd := exec.Command("go", "test", "-json", "-count=1", "-coverprofile="+profile, pkg.Path)
	cmd.Dir, cmd.Env = root, env
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	events, testErr := cmd.Output()
	saveErr := os.WriteFile(filepath.Join(dest, "events.jsonl"), events, 0600)
	_, outputErr := output.Write(events)
	if err := errors.Join(testErr, saveErr, outputErr, report.Check(pkg.Path, events)); err != nil {
		return fmt.Errorf("go test: %w\n%s", err, &stderr)
	}
	return checkProfile(profile, pkg.Files)
}

func checkProfile(profile string, files []string) error {
	if len(files) == 0 {
		return nil
	}
	data, err := os.ReadFile(profile)
	if err != nil {
		return err
	}
	return coverage.Check(data, files)
}
