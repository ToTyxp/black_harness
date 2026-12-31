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
	"strings"

	"bbx-go/internal/check/coverage"
	"bbx-go/internal/check/inventory"
	"bbx-go/internal/check/report"
)

// Run requires absolute paths to the candidate root and a fresh evidence
// directory. It forwards raw go test events even for unsuccessful packages.
func Run(root string, env []string, dir string, packages []inventory.Package, output io.Writer) error {
	if len(packages) == 0 {
		return errors.New("unit: empty package inventory")
	}
	var failures []error
	for _, pkg := range packages {
		// Exclusive creation prevents a stale profile from satisfying this run.
		dest := filepath.Join(dir, url.PathEscape(pkg.Path))
		err := os.Mkdir(dest, 0700)
		if err == nil {
			err = runPackage(root, env, dest, pkg, output)
		}
		if err != nil {
			failures = append(failures, fmt.Errorf("unit %s: %w", pkg.Path, err))
		}
	}
	return errors.Join(failures...)
}

func isDeclarationOnly(pkg inventory.Package) bool {
	return len(pkg.Files) == 0 && len(pkg.Declarations) > 0
}

func runPackage(root string, env []string, dest string, pkg inventory.Package, output io.Writer) error {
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
		cmd.Dir, cmd.Env = root, append([]string{}, env...)
		if log, err := cmd.CombinedOutput(); err != nil {
			return fmt.Errorf("go build: %w\n%s", err, log)
		}
		return nil
	}

	profile := filepath.Join(dest, "unit.cover")
	cmd := exec.Command("go", "test", "-json", "-count=1", "-coverprofile="+profile, pkg.Path)
	cmd.Dir, cmd.Env = root, append([]string{}, env...)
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
