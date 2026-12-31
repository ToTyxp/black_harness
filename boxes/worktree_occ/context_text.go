package worktree_occ

import (
	"fmt"
	"regexp"
	"strings"

	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/pysource"
	"bbx-go/vocab"
)

func contextField(key string, value any) jsonstrict.Field {
	return jsonstrict.Field{Key: key, Value: value}
}

func EncodeContext(payload any, limit int) (string, error) {
	data, err := jsonstrict.MarshalWith(payload, jsonstrict.Options{Separators: &[2]string{",", ":"}})
	if err != nil {
		return "", err
	}
	if len(data) > limit {
		return "", vocab.NewError("context", "CONTEXT_ROUNDS_EXCEEDED", "Context byte budget exceeded")
	}
	return string(data), nil
}

// Split only at CR, LF and CRLF. Keep the exact terminator; form feeds and
// Unicode line separators remain part of the source line.
func contextLines(text string) []string {
	var lines []string
	for len(text) > 0 {
		end := strings.IndexAny(text, "\r\n")
		if end < 0 {
			return append(lines, text)
		}
		if strings.HasPrefix(text[end:], "\r\n") {
			end++
		}
		lines = append(lines, text[:end+1])
		text = text[end+1:]
	}
	return lines
}

func contextSymbols(path, text string, lines []string) []pysource.PythonSymbol {
	if strings.HasSuffix(path, ".py") {
		if symbols, ok := pysource.PythonSymbols(text); ok {
			return symbols
		}
	}
	symbol := regexp.MustCompile(`^[\s\p{Z}\x0b\x1c-\x1f\x85]*(?:export\s+)?(?:async\s+)?(?:class|def|function|fn|func|interface|struct)\s+([\p{L}\p{N}_]+)`)
	symbols := []pysource.PythonSymbol{}
	for i, line := range lines {
		if match := symbol.FindStringSubmatch(line); match != nil {
			symbols = append(symbols, pysource.PythonSymbol{Name: match[1], StartLine: i + 1, EndLine: i + 1})
		}
	}
	return symbols
}

type contextKey struct {
	path, kind  string
	first, last int
}

func contextBlock(ref batchedits.ContextRef, text string, inline, clamp bool) (jsonstrict.Object, contextKey, error) {
	lines := contextLines(text)
	block := jsonstrict.Object{contextField("path", ref.Path), contextField("size", len(text)), contextField("line_count", len(lines))}
	key := contextKey{path: ref.Path, kind: "text"}
	if !inline {
		key.kind = "symbols"
		symbols := []jsonstrict.Object{}
		for _, symbol := range contextSymbols(ref.Path, text, lines) {
			symbols = append(symbols, jsonstrict.Object{
				contextField("name", symbol.Name), contextField("start_line", symbol.StartLine), contextField("end_line", symbol.EndLine),
			})
		}
		return append(block, contextField("symbols", symbols)), key, nil
	}
	start, end := 1, len(lines)
	if ref.StartLine != nil {
		start, end = *ref.StartLine, *ref.EndLine
	}
	if len(lines) == 0 && (ref.StartLine == nil || clamp && start == 1) {
		return append(block, contextField("text", "")), key, nil
	}
	if clamp {
		end = min(end, len(lines))
	}
	if start > len(lines) || end > len(lines) {
		return nil, key, vocab.NewError("context", "INVALID_CONTEXT_RANGE", ref.Path)
	}
	var numbered strings.Builder
	for n := start; n <= end; n++ {
		fmt.Fprintf(&numbered, "%d: %s", n, lines[n-1])
	}
	key.first, key.last = start, end
	return append(block, contextField("start_line", start), contextField("end_line", end), contextField("text", numbered.String())), key, nil
}
