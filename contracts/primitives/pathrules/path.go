// Package pathrules defines repository path identity, write ownership and protection.
package pathrules

import (
	"errors"
	"fmt"
	"strings"
	"unicode"
	"unicode/utf8"

	"bbx-go/contracts/primitives/pathrules/unicodecanon"
)

const (
	maxPath         = 4096
	maxPart         = 255
	maxFoldedPart   = 512
	maxPatterns     = 1024
	maxPatternRunes = 65536
	maxProduct      = 4_000_000
)

func Fold(value string) string { return unicodecanon.CaseFold(unicodecanon.NFD(value)) }

func width(s string) int { return utf8.RuneCountInString(s) }

// RepoPath validates the original spelling without trimming or rewriting it.
func RepoPath(path string) (string, error) {
	if !validRepoPath(path) {
		return "", fmt.Errorf("Invalid repository-relative path %s", quoted(path))
	}
	return path, nil
}

func validRepoPath(path string) bool {
	if !utf8.ValidString(path) || width(path) > maxPath || strings.HasPrefix(path, "~") || strings.ContainsAny(path, "\x00\\") {
		return false
	}
	for part := range strings.SplitSeq(path, "/") {
		if part == "" || part == "." || part == ".." || width(part) > maxPart || width(Fold(part)) > maxFoldedPart {
			return false
		}
	}
	return true
}

// Preserve the original repr-style diagnostics, including literal route quotes.
func quoted(s string) string {
	q := '\''
	if strings.Contains(s, "'") && !strings.Contains(s, `"`) {
		q = '"'
	}
	var out strings.Builder
	out.WriteRune(q)
	for _, r := range s {
		switch {
		case r == q || r == '\\':
			out.WriteRune('\\')
			out.WriteRune(r)
		case r == '\n' || r == '\t' || r == '\r':
			fmt.Fprintf(&out, "\\%c", map[rune]rune{'\n': 'n', '\t': 't', '\r': 'r'}[r])
		case unicode.IsPrint(r):
			out.WriteRune(r)
		case r < 256:
			fmt.Fprintf(&out, "\\x%02x", r)
		case r <= 0xffff:
			fmt.Fprintf(&out, "\\u%04x", r)
		default:
			fmt.Fprintf(&out, "\\U%08x", r)
		}
	}
	out.WriteRune(q)
	return out.String()
}

func isSpace(r rune) bool { return unicode.IsSpace(r) || r >= 0x1c && r <= 0x1f }

// ScopePatterns validates the complete set before any glob is evaluated.
func ScopePatterns(patterns []string) ([]string, error) {
	if len(patterns) > maxPatterns {
		return nil, errors.New("Scope patterns must be a bounded string array")
	}
	out := make([]string, 0, len(patterns))
	budget := maxPatternRunes
	for _, raw := range patterns {
		if width(raw) > maxPath {
			return nil, errors.New("Invalid scope pattern")
		}
		p := strings.TrimFunc(raw, isSpace)
		if strings.HasSuffix(p, "/") {
			p = strings.TrimRight(p, "/") + "/**"
		}
		if _, err := RepoPath(p); err != nil {
			return nil, err
		}
		budget -= max(width(p), width(Fold(p)))
		if budget < 0 {
			return nil, errors.New("Scope patterns too large")
		}
		out = append(out, p)
	}
	return out, nil
}

func IsMetadataPath(path string) bool {
	for part := range strings.SplitSeq(path, "/") {
		switch Fold(part) {
		case ".git", ".jj", ".task-tmp":
			return true
		}
	}
	return false
}
