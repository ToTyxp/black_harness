package unit

import (
	"bytes"
	"io"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"bbx-go/internal/check/inventory"
)

// Indices in the three-package process fixture.
const (
	release = iota
	ordinary
	daemon
)

type batchRunner func(string, []string, string, []inventory.Package, io.Writer) error

// Each batch uses its own evidence directory and writer. Only a daemon
// fixture fails. The event windows come from the actual go test processes.
func runBatches(t *testing.T, run batchRunner, reader string, batches ...[]int) [3]eventWindow {
	t.Helper()
	root, env, packages := processFixture(t, reader)
	type result struct {
		dir string
		out bytes.Buffer
		err error
	}
	results := make([]result, len(batches))
	var workers sync.WaitGroup
	for i, batch := range batches {
		r := &results[i]
		r.dir = t.TempDir()
		var selected []inventory.Package
		for _, index := range batch {
			selected = append(selected, packages[index])
		}
		workers.Go(func() { r.err = run(root, env, r.dir, selected, &r.out) })
	}
	workers.Wait()
	var spans [3]eventWindow
	for i, batch := range batches {
		r := &results[i]
		if slices.Contains(batch, daemon) {
			if r.err == nil || !strings.HasPrefix(r.err.Error(), "unit "+packages[daemon].Path+":") || !strings.Contains(r.err.Error(), "daemon failure") {
				t.Fatalf("batch %d lost failure: %v", i, r.err)
			}
		} else if r.err != nil {
			t.Fatalf("batch %d: %v", i, r.err)
		}
		var expected bytes.Buffer
		for _, index := range batch {
			p := packages[index]
			dest := filepath.Join(r.dir, url.PathEscape(p.Path))
			data, err := os.ReadFile(filepath.Join(dest, "events.jsonl"))
			if err != nil {
				t.Fatal(err)
			}
			expected.Write(data)
			if info, err := os.Stat(filepath.Join(dest, "unit.cover")); err != nil || info.Size() == 0 {
				t.Fatalf("coverage %s: %v", p.Path, err)
			}
			span := packageWindow(t, data)
			if span.failed != (index == daemon) {
				t.Fatalf("batch %d: unexpected terminal event for %s", i, p.Path)
			}
			spans[index] = span
			t.Logf("batch %d %s %s %s", i, p.Path, span.start.Format(time.RFC3339Nano), span.end.Format(time.RFC3339Nano))
		}
		if !bytes.Equal(expected.Bytes(), r.out.Bytes()) {
			t.Fatalf("batch %d: unordered or missing output", i)
		}
	}
	return spans
}

func TestIndependentRuns(t *testing.T) {
	spans := runBatches(t, Run, "daemon", []int{release}, []int{daemon})
	if !spans[release].overlaps(spans[daemon]) {
		t.Error("independent process suites blocked each other")
	}
}

func TestSharedProcessSuites(t *testing.T) {
	spans := runBatches(t, NewBudget(2, 2).Run, "ordinary", []int{release}, []int{daemon, ordinary})
	checkSuiteWindows(t, spans)
}

func TestBudgetLimits(t *testing.T) {
	// Both paths would otherwise be free to run together.
	t.Run("shared", func(t *testing.T) {
		spans := runBatches(t, NewBudget(1, 2).Run, "", []int{release}, []int{ordinary})
		if spans[release].overlaps(spans[ordinary]) {
			t.Error("shared package limit exceeded")
		}
	})
	t.Run("per-commit", func(t *testing.T) {
		spans := runBatches(t, NewBudget(2, 1).Run, "", []int{release, ordinary})
		if spans[release].overlaps(spans[ordinary]) {
			t.Error("per-commit package limit exceeded")
		}
	})
}
