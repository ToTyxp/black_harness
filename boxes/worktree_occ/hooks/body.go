package hooks

import (
	"errors"
	"fmt"
	"regexp"
	"slices"
	"strings"
	"unicode"
	"unicode/utf8"
)

const F3Format = "Format: f3-pure-git"
const identifierPattern = "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
const headerPattern = "^(?:feat|fix|refactor|test|docs|chore)\\(([^)]+)\\): (.+)$"
const trailerPattern = "(?i)^BBX-(?:Run|Slice|Round)[[:space:]\\p{Z}\\x{85}\\x{1f}]*:"

func Trailers() []string { return []string{"BBX-Run", "BBX-Slice", "BBX-Round"} }

func validIdentity(identity [3]string) bool {
	identifier := regexp.MustCompile(identifierPattern)
	for _, id := range identity {
		if !identifier.MatchString(id) || strings.Contains(id, "..") || strings.HasSuffix(id, ".lock") {
			return false
		}
	}
	return true
}

func cardWhitespace(r rune) bool  { return unicode.IsSpace(r) || r == 0x1f }
func trimCard(line string) string { return strings.TrimFunc(line, cardWhitespace) }

func cardLines(message string) []string {
	clean := strings.NewReplacer("\r\n", "\n", "\r", "\n", "\v", "\n", "\f", "\n", "\x1c", "\n", "\x1d", "\n", "\x1e", "\n", "\u0085", "\n", "\u2028", "\n", "\u2029", "\n").Replace(message)
	var lines []string
	for line := range strings.SplitSeq(clean, "\n") {
		if !strings.HasPrefix(line, "#") {
			lines = append(lines, line)
		}
	}
	for len(lines) > 0 && trimCard(lines[len(lines)-1]) == "" {
		lines = lines[:len(lines)-1]
	}
	return lines
}

func validHeader(lines []string, slice string) bool {
	if len(lines) == 0 {
		return false
	}
	m := regexp.MustCompile(headerPattern).FindStringSubmatch(lines[0])
	if m == nil || m[1] != slice {
		return false
	}
	first, _ := utf8.DecodeRuneInString(m[2])
	return !cardWhitespace(first)
}

func validateBody(lines []string, legacy bool) error {
	var body []string
	for _, line := range lines {
		if trimCard(line) != "" {
			body = append(body, line)
		}
	}
	if !legacy {
		if len(body) == 0 || body[len(body)-1] != F3Format {
			return fmt.Errorf("Commit body must end with %s", F3Format)
		}
		body = body[:len(body)-1]
	}
	keys := []string{"Intent", "Approach", "Verify"}
	if len(body) != len(keys) {
		return errors.New("Commit body requires Intent, Approach and Verify lines in order")
	}
	values := make([]string, len(body))
	for i, line := range body {
		key, v, _ := strings.Cut(line, ":")
		if key != keys[i] {
			return errors.New("Commit body requires Intent, Approach and Verify lines in order")
		}
		values[i] = v
	}
	for _, v := range values {
		if !strings.HasPrefix(v, " ") || trimCard(v) == "" {
			return errors.New("Each commit body field requires a value")
		}
	}
	return nil
}

// BodyLines checks a round's micro-card and appends its identity only once.
func BodyLines(message string, identity [3]string, stamp, legacy bool) ([]string, error) {
	if !validIdentity(identity) {
		return nil, errors.New("Invalid BBX round identity")
	}
	lines := cardLines(message)
	if !validHeader(lines, identity[1]) {
		return nil, fmt.Errorf("Commit title must use slice %s", identity[1])
	}
	expected := Trailers()
	for i := range expected {
		expected[i] += ": " + identity[i]
	}
	trailer := regexp.MustCompile(trailerPattern)
	var actual []string
	for _, line := range lines {
		if trailer.MatchString(trimCard(line)) {
			actual = append(actual, line)
		}
	}
	end := len(lines)
	if len(actual) > 0 {
		if !slices.Equal(actual, expected) || !slices.Equal(lines[end-3:], expected) || trimCard(lines[end-4]) != "" {
			return nil, errors.New("BBX trailers must match the current round and be the final trailer block")
		}
		end -= 4
	} else if !stamp {
		return nil, errors.New("Missing BBX round trailers")
	}
	if err := validateBody(lines[1:end], legacy); err != nil {
		return nil, err
	}
	if len(actual) == 0 {
		lines = append(append(lines, ""), expected...)
	}
	return lines, nil
}
