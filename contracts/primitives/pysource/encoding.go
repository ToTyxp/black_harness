package pysource

import (
	"regexp"
	"strings"
)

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
		switch strings.ReplaceAll(strings.ToLower(match[1]), "_", "-") {
		case "utf-8", "utf8", "utf-8-sig", "u8":
			return text, nil
		case "ascii", "us-ascii", "us", "646":
			if strings.IndexFunc(text, func(r rune) bool { return r > 127 }) >= 0 {
				return "", invalid(0, "non-ASCII byte in ASCII source")
			}
			return text, nil
		case "latin-1", "latin1", "iso-8859-1", "iso-latin-1", "iso8859-1":
			if strings.HasPrefix(text, "\uFEFF") {
				return "", invalid(1, "encoding conflicts with UTF-8 BOM")
			}
			var decoded strings.Builder
			for _, b := range raw {
				decoded.WriteRune(rune(b))
			}
			return decoded.String(), nil
		}
		return "", invalid(0, "unsupported source encoding: "+match[1])
	}
	return text, nil
}
