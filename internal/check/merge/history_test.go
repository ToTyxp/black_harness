package merge

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

type writeFunc func([]byte) (int, error)

func (write writeFunc) Write(data []byte) (int, error) { return write(data) }

func TestParallelReplayKeepsOrder(t *testing.T) {
	r := newRepo(t)
	first := r.commit("first")
	bad := r.commit("broken")
	third := r.commit("fixed")
	last := r.commit("last")
	ids := []string{first, bad, third, last}
	entered, done := make(chan struct{}), make(chan struct{})
	var mu sync.Mutex
	var completed []string
	active, peak := 0, 0
	failed := errors.New("invalid input")
	var output strings.Builder
	check := History{Workers: 2}
	check.Visit = func(rev Revision, w io.Writer) error {
		mu.Lock()
		active++
		peak = max(peak, active)
		mu.Unlock()
		defer func() {
			mu.Lock()
			defer mu.Unlock()
			active--
			completed = append(completed, rev.ID)
			if rev.ID == last {
				close(done)
			}
		}()
		fmt.Fprintf(w, "start %s\n", rev.ID)
		// One worker stays busy while the other drains the remaining jobs.
		// Static partitioning or serial execution cannot complete this handshake.
		var wait <-chan struct{}
		switch rev.ID {
		case first:
			close(entered)
			wait = done
		case bad:
			wait = entered
		}
		if wait != nil {
			select {
			case <-wait:
			case <-time.After(10 * time.Second):
				return errors.New("history worker stalled")
			}
		}
		fmt.Fprintf(w, "end %s\n", rev.ID)
		switch rev.ID {
		case first:
			return context.Canceled
		case bad:
			return failed
		default:
			return nil
		}
	}
	check.Output = writeFunc(func(data []byte) (int, error) {
		mu.Lock()
		defer mu.Unlock()
		if len(completed) != len(ids) {
			return 0, errors.New("published before all visits completed")
		}
		return output.Write(data)
	})
	err := Check(r.root, r.env, "", check, r.unexpected)
	if !errors.Is(err, context.Canceled) || !errors.Is(err, failed) || !strings.HasPrefix(err.Error(), "提交 "+first+" 复验失败: ") ||
		!strings.Contains(err.Error(), "\n提交 "+bad+" 复验失败: ") {
		t.Fatalf("missing or reordered errors: %v", err)
	}
	if active != 0 || peak != 2 || !slices.Equal(completed, []string{bad, third, last, first}) {
		t.Fatalf("remaining=%d peak=%d order=%v", active, peak, completed)
	}
	var expected strings.Builder
	for _, id := range ids {
		fmt.Fprintf(&expected, "start %s\nend %s\n", id, id)
	}
	if output.String() != expected.String() {
		t.Fatalf("received %q, want %q", output.String(), expected.String())
	}
}

func TestHistoryIsolatedScratch(t *testing.T) {
	r := newRepo(t)
	r.commit("a")
	head := r.commit("b")
	var output strings.Builder
	h := History{Workers: 8, Output: &output, Visit: func(rev Revision, w io.Writer) error {
		// The CLI also uses short-lived untracked directories during replay.
		dir, err := os.MkdirTemp(r.root, "task-")
		if err != nil {
			return err
		}
		if err = os.WriteFile(filepath.Join(dir, "evidence"), []byte(rev.ID), 0600); err != nil {
			return err
		}
		fmt.Fprintln(w, rev.ID)
		return os.RemoveAll(dir)
	}}
	want := r.git("rev-list", "--reverse", "--topo-order", head) + "\n"
	finals := 0
	err := Check(r.root, r.env, "", h, func(id string) error {
		finals++
		if id != head || output.String() != want {
			t.Fatalf("premature final: %s %q", id, output.String())
		}
		return nil
	})
	if err != nil || finals != 1 {
		t.Fatalf("final count %d: %v", finals, err)
	}
}

func TestHistoryOutputFailures(t *testing.T) {
	r := newRepo(t)
	first := r.commit("one")
	last := r.commit("two")
	writeErr := errors.New("disk full")
	visitErr := errors.New("bad title")
	for _, tc := range []struct {
		name  string
		write writeFunc
		want  error
	}{
		{"short", func(p []byte) (int, error) { return len(p) - 1, nil }, io.ErrShortWrite},
		{"error", func(p []byte) (int, error) { return len(p), writeErr }, writeErr},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var emitted []string
			h := History{Workers: 2, Visit: func(rev Revision, w io.Writer) error {
				fmt.Fprint(w, rev.ID)
				if rev.ID == first {
					return visitErr
				}
				return nil
			}, Output: writeFunc(func(p []byte) (int, error) {
				emitted = append(emitted, string(p))
				return tc.write(p)
			})}
			err := Check(r.root, r.env, "", h, r.unexpected)
			if !errors.Is(err, tc.want) || !errors.Is(err, visitErr) || !slices.Equal(emitted, []string{first, last}) {
				t.Fatalf("writes=%v, errors=%v", emitted, err)
			}
		})
	}
	h := History{Workers: 1, Output: io.Discard, Visit: func(rev Revision, _ io.Writer) error {
		if rev.ID == first {
			return visitErr
		}
		return nil
	}}
	err := Check(r.root, r.env, "", h, r.unexpected)
	if !errors.Is(err, visitErr) || !strings.Contains(err.Error(), last) || strings.Count(err.Error(), "缺少历史复验输出") != 1 {
		t.Fatalf("lost early failure or accepted empty success: %v", err)
	}
}

func TestMissingAndMisplacedReceipts(t *testing.T) {
	var output strings.Builder
	wrong := receipt{id: "second", data: []byte("second")}
	if err := wrong.publish("first", &output); err == nil || output.Len() != 0 {
		t.Fatalf("misplaced receipt accepted: %v", err)
	}
	h := History{Workers: 1, Output: &output, Visit: func(Revision, io.Writer) error {
		runtime.Goexit()
		return nil
	}}
	err := h.run([]Revision{{ID: "one"}, {ID: "two"}})
	if err == nil || !strings.Contains(err.Error(), "one") || !strings.Contains(err.Error(), "two") || output.Len() != 0 {
		t.Fatalf("missing work accepted: %v", err)
	}
}

func TestInvalidHistoryConfiguration(t *testing.T) {
	r := newRepo(t)
	h := serial(r.unexpected)
	for _, invalid := range []History{
		{Workers: 0, Output: h.Output, Visit: h.Visit},
		{Workers: -1, Output: h.Output, Visit: h.Visit},
		{Workers: 1, Visit: h.Visit},
		{Workers: 1, Output: h.Output},
	} {
		if err := Check(r.root, r.env, "", invalid, r.unexpected); err == nil || !strings.Contains(err.Error(), "历史复验需要") {
			t.Fatal(err)
		}
	}
	if err := Check(r.root, r.env, "", h, nil); err == nil || !strings.Contains(err.Error(), "历史复验需要") {
		t.Fatal(err)
	}
}

func TestHistoryRechecksBeforeFinal(t *testing.T) {
	for _, mode := range []string{"base", "head", "untracked", "staged"} {
		t.Run(mode, func(t *testing.T) {
			r := newRepo(t)
			base := r.commit("a")
			r.git("branch", "target", base)
			first := r.commit("b")
			head := r.commit("c")
			want := "目标或候选变化"
			if mode == "untracked" || mode == "staged" {
				want = "不干净"
			}
			var count atomic.Int32
			h := History{Workers: 2, Output: io.Discard, Visit: func(rev Revision, w io.Writer) error {
				count.Add(1)
				fmt.Fprint(w, rev.ID)
				if rev.Head != head {
					return errors.New("head ref was not frozen")
				}
				if rev.ID != first {
					return nil
				}
				switch mode {
				case "base":
					return r.command("branch", "-f", "target", head).Run()
				case "head":
					return r.command("commit", "--allow-empty", "-qm", "unexpected").Run()
				}
				if err := os.WriteFile(filepath.Join(r.root, "new"), []byte("extra"), 0600); err != nil {
					return err
				}
				if mode == "staged" {
					return r.command("add", "new").Run()
				}
				return nil
			}}
			err := Check(r.root, r.env, "target", h, r.unexpected)
			if count.Load() != 2 || err == nil || !strings.Contains(err.Error(), want) {
				t.Fatalf("visits=%d err=%v", count.Load(), err)
			}
		})
	}
}
