package integration

import (
	"bytes"
	"io"
	"strings"
	"testing"

	"bbx-go/contracts/primitives/textbudget"
)

// A reused read buffer may split a UTF-8 code point or overwrite an earlier
// chunk. The public preview must retain both edges of the original diagnostic.
func TestTextBudgetChunkedReader(t *testing.T) {
	const limit = 72
	source := strings.Repeat("头🙂\n", 100) + "尾"
	input := bytes.NewBufferString(source)
	preview, err := textbudget.NewHeadTailBytesBuffer(limit)
	if err != nil {
		t.Fatal(err)
	}
	var buf [13]byte
	for {
		n, err := input.Read(buf[:])
		preview.Feed(buf[:n])
		if err == io.EOF {
			break
		}
		if err != nil {
			t.Fatal(err)
		}
	}
	const want = "头🙂\n\n[... elided 775 bytes / 96 lines ...]\n\n头🙂\n头🙂\n尾"
	if preview.Size() != 803 || preview.Lines() != 100 || preview.Text() != want || textbudget.ClipUTF8(source, limit) != want {
		t.Fatalf("received %d bytes, %d lines, preview %q", preview.Size(), preview.Lines(), preview.Text())
	}
}
