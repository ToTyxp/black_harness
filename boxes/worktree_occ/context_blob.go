package worktree_occ

import (
	"bufio"
	"bytes"
	"fmt"
	"io"
	"unicode/utf8"

	"bbx-go/vocab"
)

func decodeContextText(data []byte) *string {
	if bytes.IndexByte(data, 0) >= 0 || !utf8.Valid(data) {
		return nil
	}
	text := string(data)
	return &text
}

func ContextTextBlob(repo string, entry Entry) (*string, error) {
	if !IsRegular(entry.Mode) {
		return nil, nil
	}
	data, err := Output(repo, "cat-file", "blob", entry.OID)
	if err != nil {
		return nil, err
	}
	return decodeContextText(data), nil
}

type readContextBlob func(Entry) (*string, error)

// One cat-file process serves the whole batch. Callers publish pins only after
// the subprocess exits successfully, including when its final reply was valid.
func withContextBlobs(repo string, regular int, use func(readContextBlob) error) error {
	if regular <= 1 {
		return use(func(e Entry) (*string, error) { return ContextTextBlob(repo, e) })
	}
	return BlobBatch(repo, func(input io.Writer, output *bufio.Reader) error {
		return use(func(e Entry) (*string, error) { return contextBatchEntry(input, output, e) })
	})
}

func contextBatchEntry(input io.Writer, output *bufio.Reader, e Entry) (*string, error) {
	if !IsRegular(e.Mode) {
		return nil, nil
	}
	if _, err := fmt.Fprintln(input, e.OID); err != nil {
		return nil, vocab.NewError("git", "GIT_FAILED", err.Error())
	}
	header, err := output.ReadSlice('\n')
	if err != nil || string(header) != fmt.Sprintf("%s blob %d\n", e.OID, e.Size) {
		return nil, vocab.NewError("git", "GIT_FAILED", "Unexpected blob header")
	}
	data := make([]byte, e.Size)
	if _, err := io.ReadFull(output, data); err != nil {
		return nil, vocab.NewError("git", "GIT_FAILED", "Incomplete blob")
	}
	if term, err := output.ReadByte(); err != nil || term != '\n' {
		return nil, vocab.NewError("git", "GIT_FAILED", "Incomplete blob")
	}
	return decodeContextText(data), nil
}
