// Package textbudget bounds UTF-8 diagnostic previews by encoded byte count.
package textbudget

import (
	"bytes"
	"errors"
	"fmt"
	"strings"
	"unicode/utf8"
)

// ClipUTF8 replaces malformed input before budgeting the complete stream.
func ClipUTF8[T ~string | ~[]byte](value T, limit int) string {
	raw := []byte(value)
	if !utf8.Valid(raw) {
		raw = []byte(decode(raw, true))
	}
	return ClipUTF8Edges(raw, raw, len(raw), bytes.Count(raw, []byte{'\n'}), limit)
}

// decode matches the source contract's replace and ignore modes. An incomplete
// valid prefix of a code point gets one replacement, not one per byte.
func decode(raw []byte, replace bool) string {
	var out strings.Builder
	for len(raw) != 0 {
		r, n := utf8.DecodeRune(raw)
		if r == utf8.RuneError && n == 1 {
			for n < len(raw) && !utf8.FullRune(raw[:n+1]) {
				n++
			}
			if replace {
				out.WriteRune(utf8.RuneError)
			}
		} else {
			out.Write(raw[:n])
		}
		raw = raw[n:]
	}
	return out.String()
}

func marker(missing, lines int) string {
	return fmt.Sprintf("\n[... elided %d bytes / %d lines ...]\n", missing, lines)
}

// ClipUTF8Edges takes the first and last limit bytes of a scanned stream,
// its original byte count and LF count. Incomplete edges are discarded.
func ClipUTF8Edges(first, last []byte, size, newlines, limit int) string {
	if limit <= 0 {
		return ""
	}
	if size <= limit {
		text := decode(first, true)
		if len(text) <= limit {
			return text
		}
		return ClipUTF8(text, limit)
	}
	available := limit - len(marker(size, newlines))
	if available < 0 {
		return decode(first[:min(limit, len(first))], false)
	}
	headSize := available * 3 / 10
	tailSize := available - headSize
	head := decode(first[:min(len(first), headSize)], false)
	tail := decode(last[max(0, len(last)-tailSize):], false)
	missing := size - len(head) - len(tail)
	lines := newlines - strings.Count(head, "\n") - strings.Count(tail, "\n")
	return head + marker(missing, lines) + tail
}

// HeadTailBytesBuffer keeps at most limit bytes at either end of a stream.
type HeadTailBytesBuffer struct {
	limit, size, lines int
	head, tail         []byte
}

func NewHeadTailBytesBuffer(limit int) (*HeadTailBytesBuffer, error) {
	if limit < 0 {
		return nil, errors.New("Expected a nonnegative byte limit")
	}
	return &HeadTailBytesBuffer{limit: limit}, nil
}

func (b *HeadTailBytesBuffer) Feed(chunk []byte) {
	b.size += len(chunk)
	b.lines += bytes.Count(chunk, []byte{'\n'})
	b.head = append(b.head, chunk[:min(len(chunk), b.limit-len(b.head))]...)
	b.tail = append(b.tail, chunk[max(0, len(chunk)-b.limit):]...)
	b.tail = b.tail[max(0, len(b.tail)-b.limit):]
}

func (b *HeadTailBytesBuffer) Size() int  { return b.size }
func (b *HeadTailBytesBuffer) Lines() int { return b.lines }

func (b *HeadTailBytesBuffer) Text() string {
	return ClipUTF8Edges(b.head, b.tail, b.size, b.lines, b.limit)
}
