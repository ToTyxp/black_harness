package pysource

import (
	"bytes"
	"fmt"
	"strings"
)

func bomConflict(line int, spelling, codec string) *SyntaxError {
	// CPython normalizes the Latin-1 family before it checks the BOM.
	if codec == "latin-1" {
		spelling = "iso-8859-1"
	}
	return invalid(line, "encoding problem: "+spelling+" with BOM")
}

// Byte compilation terminates the last physical line before the codec
// decides whether a sequence is incomplete.
func compilerBytes(data []byte) []byte {
	text := sourceNewlines(string(data))
	if !strings.HasSuffix(text, "\n") {
		text += "\n"
	}
	return []byte(text)
}

func codecDecodeError(codec string, data []byte, index, size int, reason string) *SyntaxError {
	// The decoder sees physical CRLF pairs as a single byte.
	position := index - bytes.Count(data[:index], []byte("\r\n"))
	if size > 1 {
		return invalid(0, fmt.Sprintf("'%s' codec can't decode bytes in position %d-%d: %s", codec, position, position+size-1, reason))
	}
	return invalid(0, fmt.Sprintf("'%s' codec can't decode byte 0x%02x in position %d: %s", codec, data[index], position, reason))
}
