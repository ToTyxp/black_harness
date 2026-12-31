package batchedits

import (
	"bytes"
	"cmp"
	"errors"
	"fmt"
	"slices"
	"strings"
	"unicode/utf8"
)

// ApplyBatchEdits returns a separate snapshot or no result at all. Callers
// supply regular files and enforce scope and modes before persistence.
func ApplyBatchEdits(files map[string][]byte, edits []BatchEdit) (map[string][]byte, error) {
	groups, err := validatedGroups(edits)
	if err != nil {
		return nil, err
	}
	if len(groups) == 0 {
		return nil, errors.New("Empty batch delta")
	}
	result := make(map[string][]byte, len(files))
	for path, data := range files {
		result[path] = bytes.Clone(data)
	}
	for _, group := range groups {
		edit := group[0]
		path, source := edit.Path, edit.Path
		if edit.FromPath != nil {
			source = *edit.FromPath
		}
		if _, exists := files[path]; exists && (edit.Op == "create" || edit.Op == "rename") {
			return nil, fmt.Errorf("Destination exists: %s", path)
		}
		data, exists := files[source]
		if !exists && edit.Op != "create" {
			return nil, fmt.Errorf("Missing file: %s", source)
		}
		switch edit.Op {
		case "create":
			result[path] = []byte(*edit.New)
		case "replace", "edit":
			updated, err := replaceEdits(data, group)
			if err != nil {
				return nil, err
			}
			result[path] = updated
		case "delete":
			delete(result, path)
		case "rename":
			result[path] = result[source]
			delete(result, source)
		}
	}
	return result, nil
}

// lineOffsets records only requested boundaries. Count CRLF as a single
// terminator, and bare LF and CR separately, just like the context reader.
func lineOffsets(text string, edits []BatchEdit) (map[int]int, error) {
	offsets := make(map[int]int)
	last := 0
	for _, e := range edits {
		if e.StartLine != nil {
			offsets[*e.StartLine-1] = 0
			offsets[*e.EndLine] = 0
			last = max(last, *e.EndLine)
		}
	}
	cursor := 0
	for n := 1; n <= last; n++ {
		if cursor == len(text) {
			return nil, fmt.Errorf("Line range out of bounds in %s", edits[0].Path)
		}
		end := strings.IndexAny(text[cursor:], "\r\n")
		if end < 0 {
			cursor = len(text)
		} else {
			cursor += end
			if strings.HasPrefix(text[cursor:], "\r\n") {
				cursor++
			}
			cursor++
		}
		if _, needed := offsets[n]; needed {
			offsets[n] = cursor
		}
	}
	return offsets, nil
}

type span struct {
	start, end int
	newText    string
}

func rangeText(base, replacement string) string {
	if replacement != "" && !strings.HasSuffix(replacement, "\r") && !strings.HasSuffix(replacement, "\n") {
		for _, term := range []string{"\r\n", "\n", "\r"} {
			if strings.HasSuffix(base, term) {
				return replacement + term
			}
		}
	}
	return replacement
}

// UTF-8 byte offsets preserve the ordering of the original character spans.
func editSpan(text string, offsets map[int]int, e BatchEdit) (span, error) {
	if e.Op == "replace" {
		return span{0, len(text), *e.New}, nil
	}
	if e.Old != nil {
		start := strings.Index(text, *e.Old)
		if start < 0 || strings.Contains(text[start+1:], *e.Old) {
			return span{}, fmt.Errorf("Missing or ambiguous anchor in %s", e.Path)
		}
		return span{start, start + len(*e.Old), *e.New}, nil
	}
	start, end := offsets[*e.StartLine-1], offsets[*e.EndLine]
	return span{start, end, rangeText(text[start:end], *e.New)}, nil
}

// The original decoder reports byte positions, including partial multibyte
// sequences. A valid U+FFFD rune occupies three bytes and must pass through.
func checkUTF8(data []byte) error {
	for i := 0; i < len(data); {
		r, n := utf8.DecodeRune(data[i:])
		if r != utf8.RuneError || n != 1 {
			i += n
			continue
		}
		end, reason := i+1, "invalid start byte"
		if !utf8.FullRune(data[i:end]) {
			for end < len(data) && !utf8.FullRune(data[i:end+1]) {
				end++
			}
			reason = "invalid continuation byte"
			if end == len(data) {
				reason = "unexpected end of data"
			}
		}
		if end == i+1 {
			return fmt.Errorf("'utf-8' codec can't decode byte 0x%02x in position %d: %s", data[i], i, reason)
		}
		return fmt.Errorf("'utf-8' codec can't decode bytes in position %d-%d: %s", i, end-1, reason)
	}
	return nil
}

func replaceEdits(data []byte, edits []BatchEdit) ([]byte, error) {
	if err := checkUTF8(data); err != nil {
		return nil, err
	}
	text := string(data)
	if strings.ContainsRune(text, 0) {
		return nil, errors.New("Cannot edit binary data")
	}
	offsets, err := lineOffsets(text, edits)
	if err != nil {
		return nil, err
	}
	spans := make([]span, 0, len(edits))
	for _, e := range edits {
		s, err := editSpan(text, offsets, e)
		if err != nil {
			return nil, err
		}
		spans = append(spans, s)
	}
	slices.SortFunc(spans, func(a, b span) int {
		return cmp.Or(cmp.Compare(a.start, b.start), cmp.Compare(a.end, b.end), strings.Compare(a.newText, b.newText))
	})
	updated := make([]byte, 0, len(data))
	cursor := 0
	for _, s := range spans {
		if s.start < cursor {
			return nil, errors.New("Overlapping batch edit anchors")
		}
		if text[s.start:s.end] == s.newText {
			return nil, fmt.Errorf("Unchanged edit in %s", edits[0].Path)
		}
		updated = append(updated, text[cursor:s.start]...)
		updated = append(updated, s.newText...)
		cursor = s.end
	}
	updated = append(updated, text[cursor:]...)
	if bytes.Equal(updated, data) {
		return nil, fmt.Errorf("Empty file delta in %s", edits[0].Path)
	}
	return updated, nil
}
