package unicodecanon

import (
	"encoding/binary"
	"sort"
)

func inIdentifierRanges(table string, r rune) bool {
	const width = 8
	point := uint32(r)
	i := sort.Search(len(table)/width, func(i int) bool {
		return binary.BigEndian.Uint32([]byte(table[i*width+4:(i+1)*width])) >= point
	})
	return i < len(table)/width && binary.BigEndian.Uint32([]byte(table[i*width:i*width+4])) <= point
}

// IsIdentifierStart implements the first-scalar rule of Python identifiers,
// including underscore. Keyword classification belongs to the parser.
func IsIdentifierStart(r rune) bool { return inIdentifierRanges(identifierStarts, r) }

// IsIdentifierContinue accepts an identifier start or a continuation-only
// scalar, including decimal digits and permitted combining marks.
func IsIdentifierContinue(r rune) bool {
	return IsIdentifierStart(r) || inIdentifierRanges(continuationOnly, r)
}
