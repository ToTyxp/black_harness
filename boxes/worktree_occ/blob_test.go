package worktree_occ

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
)

func TestOCCBlobContract(t *testing.T) {
	var f struct {
		Baseline string
		Cases    []struct {
			Source  string
			Changed []string
			Files   map[string]string
		}
	}
	data, err := os.ReadFile("../../tests/fixtures/occ_blob.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	if f.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(f.Cases) == 0 {
		t.Fatal("missing original Git blob cases")
	}
	for _, tc := range f.Cases {
		repo := gitTestRepo(t)
		if err := os.Mkdir(filepath.Join(repo, "src"), 0700); err != nil {
			t.Fatal(err)
		}
		base := gitTestCommit(t, repo, "src/data.py", tc.Source)
		oid := gitTestLine(t, repo, "rev-parse", "HEAD:src/data.py")
		gitTestCommit(t, repo, "src/data.py", "different")
		got, err := BaseSources(repo, base, tc.Changed)
		if err != nil || !maps.Equal(got, tc.Files) {
			t.Fatalf("pinned base: %v %v", got, err)
		}
		err = BlobBatch(repo, func(in io.Writer, out *bufio.Reader) error {
			for range 2 {
				if _, err := fmt.Fprintln(in, oid); err != nil {
					return err
				}
				want := fmt.Sprintf("%s blob %d\n%s\n", oid, len(tc.Source), tc.Source)
				data := make([]byte, len(want))
				if _, err := io.ReadFull(out, data); err != nil {
					return err
				}
				if string(data) != want {
					return fmt.Errorf("received %q want %q", data, want)
				}
			}
			return nil
		})
		if err != nil {
			t.Fatal(err)
		}
	}
}

func TestOCCBatchFailure(t *testing.T) {
	repo := gitTestRepo(t)
	missing := filepath.Join(repo, "missing")
	var stderr diagnostics
	huge := bytes.Repeat([]byte{'x'}, maxBatchDiagnostics+1)
	if n, err := stderr.Write(huge); err != nil || n != len(huge) || stderr.data.Len() != maxBatchDiagnostics {
		t.Fatalf("diagnostic limit %d %v", n, err)
	}
	domain := errors.New("invalid syntax")
	for _, tc := range []struct {
		dir      string
		callback error
	}{{repo, domain}, {repo, syscall.EPIPE}, {missing, nil}, {missing, syscall.EPIPE}, {missing, domain}} {
		err := BlobBatch(tc.dir, func(io.Writer, *bufio.Reader) error { return tc.callback })
		if tc.callback == domain {
			if !errors.Is(err, domain) {
				t.Fatalf("lost callback error: %v", err)
			}
		} else {
			requireGitError(t, err, "GIT_FAILED")
		}
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	cmd := gitProcess(ctx, repo, nil, "status")
	cmd.Stdin = strings.NewReader("")
	requireGitError(t, streamBlobs(cmd, cancel, nil), "GIT_FAILED")
	cmd = gitProcess(ctx, repo, nil, "status")
	cmd.Stdout = io.Discard
	requireGitError(t, streamBlobs(cmd, cancel, nil), "GIT_FAILED")
	t.Setenv("PATH", t.TempDir())
	requireGitError(t, BlobBatch(repo, nil), "GIT_FAILED")
}

func TestOCCReadBaseFailures(t *testing.T) {
	repo := gitTestRepo(t)
	base := gitTestCommit(t, repo, "data.py", "\xff")
	for _, paths := range [][]string{nil, {"missing.py"}, {"data.py"}} {
		if got, err := BaseSources(repo, base, paths); err != nil || len(got) != 0 {
			t.Fatalf("expected no sources: %v %v", got, err)
		}
	}
	_, err := BaseSources(repo, "unknown", []string{"data.py"})
	requireGitError(t, err, "GIT_FAILED")
	blobs := []sourceBlob{{"data.py", "abcd"}}
	_, err = readBaseSources(filepath.Join(repo, "missing"), blobs)
	requireGitError(t, err, "GIT_FAILED")
	for _, bad := range []string{"abcd missing\n", "abcd blob 3\na", "abcd blob 1\na!"} {
		_, err := parseBaseSources(blobs, []byte(bad))
		requireGitError(t, err, "GIT_FAILED")
	}
}
