package worktree_occ

import (
	"bufio"
	"bytes"
	"context"
	"errors"
	"io"
	"os/exec"
	"strconv"
	"strings"
	"syscall"
	"time"
	"unicode/utf8"

	"bbx-go/contracts/primitives/sourcemetrics"
	"bbx-go/vocab"
)

const (
	maxBatchDiagnostics = 65536
	batchAbortTimeout   = 2 * time.Second
)

type diagnostics struct{ data bytes.Buffer }

func (d *diagnostics) Write(p []byte) (int, error) {
	d.data.Write(p[:min(len(p), maxBatchDiagnostics-d.data.Len())])
	return len(p), nil
}

// BlobBatch owns both pipes for the lifetime of use. No worker can inherit
// another batch's stderr or mask a failed Git process with a broken pipe.
func BlobBatch(repo string, use func(io.Writer, *bufio.Reader) error) error {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	return streamBlobs(gitProcess(ctx, repo, nil, "cat-file", "--batch"), cancel, use)
}

func streamBlobs(cmd *exec.Cmd, cancel context.CancelFunc, use func(io.Writer, *bufio.Reader) error) (err error) {
	var stderr diagnostics
	cmd.Stderr = &stderr
	in, err := cmd.StdinPipe()
	if err != nil {
		return gitIOError(err)
	}
	out, err := cmd.StdoutPipe()
	if err != nil {
		in.Close()
		return gitIOError(err)
	}
	if err := cmd.Start(); err != nil {
		return gitIOError(err)
	}
	defer func() {
		in.Close()
		if err != nil {
			out.Close()
			timer := time.AfterFunc(batchAbortTimeout, cancel)
			defer timer.Stop()
		}
		wait := cmd.Wait()
		if wait != nil && batchFailureRelevant(err) {
			err = gitFailure(GitResult{Stderr: stderr.data.Bytes(), ReturnCode: cmd.ProcessState.ExitCode()}, "cat-file")
		} else if errors.Is(err, syscall.EPIPE) {
			err = gitIOError(err)
		}
	}()
	return use(in, bufio.NewReader(out))
}

func gitIOError(err error) error { return vocab.NewError("git", "GIT_FAILED", err.Error()) }

func batchFailureRelevant(err error) bool {
	var failure *vocab.BbxError
	return err == nil || errors.Is(err, syscall.EPIPE) || errors.As(err, &failure) && failure.Phase == "git" && failure.Code == "GIT_FAILED"
}

type sourceBlob struct{ name, oid string }

// BaseSources reads only changed, tracked production sources at the pinned tree.
func BaseSources(repo, base string, changed []string) (map[string]string, error) {
	wanted := map[string]bool{}
	for _, name := range sourcemetrics.HotspotPaths(changed) {
		wanted[name] = true
	}
	if len(wanted) == 0 {
		return map[string]string{}, nil
	}
	tree, err := Output(repo, "ls-tree", "-r", "-z", base)
	if err != nil {
		return nil, err
	}
	var blobs []sourceBlob
	for _, entry := range nulPaths(tree) {
		header, name, _ := strings.Cut(entry, "\t")
		if wanted[name] && (strings.HasPrefix(header, "100644 ") || strings.HasPrefix(header, "100755 ")) {
			oid := strings.Fields(header)[2]
			blobs = append(blobs, sourceBlob{name, oid})
		}
	}
	return readBaseSources(repo, blobs)
}

func readBaseSources(repo string, blobs []sourceBlob) (map[string]string, error) {
	var input strings.Builder
	for _, b := range blobs {
		input.WriteString(b.oid + "\n")
	}
	if len(blobs) == 0 {
		return map[string]string{}, nil
	}
	res, err := RunGit(repo, GitOptions{Input: []byte(input.String())}, "cat-file", "--batch")
	if err != nil {
		return nil, err
	}
	return parseBaseSources(blobs, res.Stdout)
}

func parseBaseSources(blobs []sourceBlob, data []byte) (map[string]string, error) {
	result := map[string]string{}
	for _, blob := range blobs {
		header, rest, ok := bytes.Cut(data, []byte{'\n'})
		size, kind := strings.CutPrefix(string(header), blob.oid+" blob ")
		n, err := strconv.Atoi(size)
		if !ok || !kind || err != nil || n < 0 {
			return nil, vocab.NewError("git", "GIT_FAILED", "Missing base blob for "+blob.name)
		}
		if n >= len(rest) || rest[n] != '\n' {
			return nil, vocab.NewError("git", "GIT_FAILED", "Incomplete base blob for "+blob.name)
		}
		if utf8.Valid(rest[:n]) {
			result[blob.name] = strings.NewReplacer("\r\n", "\n", "\r", "\n").Replace(string(rest[:n]))
		}
		data = rest[n+1:]
	}
	return result, nil
}
