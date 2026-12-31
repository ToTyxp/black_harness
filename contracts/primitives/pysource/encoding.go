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
		break
	}
	return text, nil
}
