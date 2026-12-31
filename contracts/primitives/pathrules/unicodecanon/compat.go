package unicodecanon

import "strings"

// NFKC normalizes identifier spellings. Expand only compatibility mappings,
// then use NFC across the entire result so adjacent input scalars can combine.
// File ownership continues to use NFD followed by CaseFold.
func NFKC(text string) string {
	var expanded strings.Builder
	for _, r := range text {
		for part := rune(0); ; part++ {
			piece := lookup(compatibility, r, part)
			if piece == "" {
				if part == 0 {
					expanded.WriteRune(r)
				}
				break
			}
			expanded.WriteString(piece)
		}
	}
	return NFC(expanded.String())
}
