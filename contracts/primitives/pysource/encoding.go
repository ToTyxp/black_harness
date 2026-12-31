package pysource

import (
	"regexp"
	"strings"
)

// CPython normalizes these source declarations before testing for a BOM
// conflict. Other aliases (utf8, u8, cp65001) resolve only after that check.
func sourceCodec(raw string) string {
	name := strings.ReplaceAll(strings.ToLower(raw), "_", "-")
	for _, base := range []string{"utf-8", "latin-1", "iso-8859-1", "iso-latin-1"} {
		if strings.HasPrefix(name, base+"-") {
			return base
		}
	}
	return name
}

// Only byte-input compilation interprets source encoding declarations.
// The advisory and outline APIs already receive decoded source text.
func decodeSource(raw []byte) (string, *SyntaxError) {
	text := string(raw)
	head := strings.TrimPrefix(text, "\uFEFF")
	for range 2 {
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
		if strings.HasPrefix(text, "\uFEFF") && name != "utf-8" {
			return "", invalid(1, "encoding conflicts with UTF-8 BOM")
		}
		switch name {
		case "utf-8", "utf8", "u8", "cp65001":
			return text, nil
		case "ascii", "us-ascii", "us", "646":
			if strings.IndexFunc(text, func(r rune) bool { return r > 127 }) >= 0 {
				return "", invalid(0, "non-ASCII byte in ASCII source")
			}
			return text, nil
		case "latin-1", "latin1", "iso-8859-1", "iso-latin-1", "iso8859-1":
			var decoded strings.Builder
			for _, b := range raw {
				decoded.WriteRune(rune(b))
			}
			return decoded.String(), nil
		}
		table := []rune(sourcePage(name))
		if len(table) == 0 {
			return "", invalid(0, "unsupported source encoding: "+match[1])
		}
		var decoded strings.Builder
		for _, b := range raw {
			r := rune(b)
			if b >= 128 {
				r = table[b-128]
			}
			if r == '\uFFFD' {
				return "", invalid(0, "undefined byte in "+name+" source")
			}
			decoded.WriteRune(r)
		}
		return decoded.String(), nil
	}
	return text, nil
}
