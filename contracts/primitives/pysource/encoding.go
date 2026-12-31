package pysource

import (
	"encoding/binary"
	"regexp"
	"strings"
	"unicode/utf16"
	"unicode/utf8"
)

func sourceNewlines(source string) string {
	return strings.ReplaceAll(strings.ReplaceAll(source, "\r\n", "\n"), "\r", "\n")
}

// CPython normalizes these source declarations before testing for a BOM
// conflict. Other aliases (utf8, u8, cp65001) resolve only after that check.
func sourceCodec(raw string) string {
	name := strings.ReplaceAll(strings.ToLower(raw), "_", "-")
	for _, base := range []string{"utf-8", "latin-1", "iso-8859-1", "iso-latin-1"} {
		if name == base || strings.HasPrefix(name, base+"-") {
			if base == "utf-8" {
				return base
			}
			return "latin-1"
		}
	}
	return name
}

// After the BOM check, collapse separator runs and resolve registered
// aliases. Dots can stand for separators in aliases only. For example,
// windows.1252 denotes a codec, but utf.8 is not a registered alias.
func registeredCodec(name string) string {
	parts := strings.FieldsFunc(name, func(c rune) bool { return c == '-' })
	key := strings.Join(parts, "-")
	if alias := sourceAlias(key); alias != "" {
		return alias
	}
	if strings.Contains(key, ".") {
		return sourceAlias(strings.ReplaceAll(key, ".", "-"))
	}
	return key
}

// Only byte-input compilation interprets source encoding declarations.
// The advisory and outline APIs already receive decoded source text.
func decodeSource(raw []byte) (string, *SyntaxError) {
	text := string(raw)
	if strings.IndexByte(text, 0) >= 0 {
		return "", &SyntaxError{Message: "source code string cannot contain null bytes", noLocation: true}
	}
	head := strings.TrimPrefix(text, "\uFEFF")
	for row := range 2 {
		i := strings.IndexAny(head, "\r\n")
		line := head
		if i >= 0 {
			cr := head[i] == '\r'
			line, head = head[:i], head[i+1:]
			if cr {
				head = strings.TrimPrefix(head, "\n")
			}
		} else {
			head = ""
		}
		line = strings.TrimLeft(line, " \t\f")
		if line == "" {
			continue
		}
		if line[0] != '#' {
			break
		}
		match := regexp.MustCompile(`coding[:=][ \t]*([-_.a-zA-Z0-9]+)`).FindStringSubmatch(line)
		if match == nil {
			continue
		}
		name := sourceCodec(match[1])
		// Native UTF-8 reports the physical line in the scanner. Codecs
		// resolved later by alias report byte decoding errors at line zero.
		if name == "utf-8" {
			return text, nil
		}
		if strings.HasPrefix(text, "\uFEFF") {
			return "", bomConflict(row+1, match[1], name)
		}
		name = registeredCodec(name)
		var table []rune
		switch name {
		case "utf-8", "utf-8-sig":
			if !utf8.Valid(raw) {
				return "", invalid(0, "invalid UTF-8 source")
			}
			return text, nil
		case "utf-16":
			return decodeWide(raw, binary.NativeEndian)
		case "utf-16-le":
			return decodeWide(raw, binary.LittleEndian)
		case "utf-16-be":
			return decodeWide(raw, binary.BigEndian)
		case "ascii":
			if pos := strings.IndexFunc(text, func(r rune) bool { return r > 127 }); pos >= 0 {
				return "", codecDecodeError(name, raw, pos, 1, "ordinal not in range(128)")
			}
			return text, nil
		case "latin-1":
			// Latin-1 maps each byte directly to the same scalar.
		default:
			if page := chineseEncoding(name); page.pairs != nil {
				return page.decode(raw, name)
			}
			table = []rune(sourcePage(name))
			if len(table) == 0 {
				return "", invalid(0, "unknown encoding: "+match[1])
			}
		}
		// A page stores the suffix that needs translation. Latin-1 has
		// none, ASCII-compatible pages store 128 bytes, others all 256.
		offset := 256 - len(table)
		if offset == 0 {
			// Normalize physical newlines before a page can remap LF.
			raw = []byte(sourceNewlines(text))
		}
		var decoded strings.Builder
		for pos, b := range raw {
			r := rune(b)
			if i := int(b) - offset; i >= 0 {
				r = table[i]
			}
			if r == '\uFFFD' {
				return "", codecDecodeError("charmap", raw, pos, 1, "character maps to <undefined>")
			}
			decoded.WriteRune(r)
		}
		return decoded.String(), nil
	}
	return text, nil
}

// An ASCII coding declaration can request a UTF-16 decoder even though
// ordinary UTF-16 source files contain forbidden NUL bytes. Distinguish a
// failed decode from a successfully decoded but ill-formed first statement.
func decodeWide(raw []byte, order binary.ByteOrder) (string, *SyntaxError) {
	if len(raw)%2 != 0 {
		return "", invalid(0, "truncated UTF-16 source")
	}
	var decoded strings.Builder
	for len(raw) > 0 {
		r := rune(order.Uint16(raw))
		raw = raw[2:]
		if utf16.IsSurrogate(r) {
			if len(raw) == 0 {
				return "", invalid(0, "truncated UTF-16 pair")
			}
			r = utf16.DecodeRune(r, rune(order.Uint16(raw)))
			if r == utf8.RuneError {
				return "", invalid(0, "invalid UTF-16 pair")
			}
			raw = raw[2:]
		}
		decoded.WriteRune(r)
	}
	return decoded.String(), nil
}
