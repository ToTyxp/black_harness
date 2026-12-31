package pysource

import "strings"

// Both source codecs interpret unescaped bytes as Latin-1. Decoding only
// shrinks the rune buffer. Keep surrogate values until all escapes have been
// checked, since a later malformed escape takes precedence over UTF-8 output.
func decodeEscapeSource(data []byte, raw bool) (string, *SyntaxError) {
	chars := make([]rune, len(data))
	for i, b := range data {
		chars[i] = rune(b)
	}
	out := chars[:0]
	// Source-level named escapes have no quote or single-line boundary.
	mode := literalMode{raw: raw, triple: true}
	for i := 0; i < len(data); {
		if data[i] != '\\' {
			out = append(out, chars[i])
			i++
			continue
		}
		// compilerBytes terminates the input with a physical newline.
		next := data[i+1]
		switch {
		case next == 'u' || next == 'U' || !raw && (next == 'x' || next == 'N'):
			value, n, reason := mode.escapeValue(chars[i+1:])
			if reason != "" {
				codec := "unicodeescape"
				if raw {
					codec = "rawunicodeescape"
				}
				return "", codecDecodeError(codec, data, i, n+1, reason)
			}
			out = append(out, value)
			i += n + 1
		case raw:
			// Consume backslashes in pairs. An odd last one can introduce
			// a Unicode escape but all other raw bytes pass through.
			out = append(out, chars[i], chars[i+1])
			i += 2
		case next >= '0' && next <= '7':
			value, n := octalEscape(data[i+1:])
			out = append(out, value)
			i += n + 1
		case next == '\n':
			i += 2
		default:
			out = appendSimpleEscape(out, next)
			i += 2
		}
	}
	return decodedSourceRunes(out)
}

func octalEscape(data []byte) (rune, int) {
	var value rune
	n := 0
	for n < len(data) && n < 3 && data[n] >= '0' && data[n] <= '7' {
		value = value*8 + rune(data[n]-'0')
		n++
	}
	return value, n
}

func appendSimpleEscape(out []rune, b byte) []rune {
	if b == '\\' || b == '\'' || b == '"' {
		return append(out, rune(b))
	}
	if i := strings.IndexByte("abfnrtv", b); i >= 0 {
		return append(out, rune("\a\b\f\n\r\t\v"[i]))
	}
	return append(out, '\\', rune(b))
}
