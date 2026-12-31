package pysource

import (
	"bytes"
	"fmt"
)

func bomConflict(line int, spelling, codec string) *SyntaxError {
	// CPython normalizes the Latin-1 family before it checks the BOM.
	if codec == "latin-1" {
		spelling = "iso-8859-1"
	}
	return invalid(line, "encoding problem: "+spelling+" with BOM")
}

func codecByteError(codec string, data []byte, index int, reason string) *SyntaxError {
	// The decoder sees physical CRLF pairs as a single byte.
	position := index - bytes.Count(data[:index], []byte("\r\n"))
	return invalid(0, fmt.Sprintf("'%s' codec can't decode byte 0x%02x in position %d: %s", codec, data[index], position, reason))
}
