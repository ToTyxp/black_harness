// Package unicodecanon supplies the scalar operations used by BBX path rules.
// It uses the Python baseline's Unicode version independently of the Go release.
package unicodecanon

import (
	"sort"
	"strings"
	"unicode/utf8"
)

const (
	syllable      = 0xAC00
	lead          = 0x1100
	vowel         = 0x1161
	tail          = 0x11A7
	leadCount     = 19
	vowelCount    = 21
	tailCount     = 28
	block         = vowelCount * tailCount
	syllableCount = leadCount * block
)

func lookup(table string, first, second rune) string {
	const width = 20
	var key [8]byte
	utf8.EncodeRune(key[:4], first)
	utf8.EncodeRune(key[4:], second)
	i, found := sort.Find(len(table)/width, func(i int) int {
		start := i * width
		return strings.Compare(string(key[:]), table[start:start+len(key)])
	})
	if !found {
		return ""
	}
	return strings.TrimRight(table[i*width+len(key):(i+1)*width], "\x00")
}

// Combining returns the canonical combining class of r.
func Combining(r rune) int {
	if value := lookup(classes, r, 0); value != "" {
		return int(value[0])
	}
	return 0
}

// CaseFold applies full, locale-independent case folding without normalizing.
func CaseFold(s string) string {
	var out strings.Builder
	start := 0
	for i, r := range s {
		if replacement := lookup(folds, r, 0); replacement != "" {
			out.WriteString(s[start:i])
			out.WriteString(replacement)
			start = i + utf8.RuneLen(r)
		}
	}
	if start == 0 {
		return s
	}
	out.WriteString(s[start:])
	return out.String()
}

func isSyllable(r rune) bool {
	return r >= syllable && r < syllable+syllableCount
}

func appendDecomposition(dst []rune, r rune) []rune {
	if isSyllable(r) {
		index := r - syllable
		dst = append(dst, lead+index/block, vowel+index%block/tailCount)
		if t := index % tailCount; t != 0 {
			dst = append(dst, tail+t)
		}
		return dst
	}
	if expanded := lookup(decompositions, r, 0); expanded != "" {
		return append(dst, []rune(expanded)...)
	}
	return append(dst, r)
}

// NFD performs canonical decomposition, keeping equal-class marks in order.
func NFD(s string) string {
	out := make([]rune, 0, len(s))
	for _, r := range s {
		out = appendDecomposition(out, r)
	}
	for i := 1; i < len(out); i++ {
		class := Combining(out[i])
		if class != 0 {
			for j := i; j > 0 && Combining(out[j-1]) > class; j-- {
				out[j-1], out[j] = out[j], out[j-1]
			}
		}
	}
	return string(out)
}

func compose(a, b rune) (rune, bool) {
	if a >= lead && a < lead+leadCount && b >= vowel && b < vowel+vowelCount {
		return syllable + (a-lead)*block + (b-vowel)*tailCount, true
	}
	if isSyllable(a) && (a-syllable)%tailCount == 0 && b > tail && b < tail+tailCount {
		return a + (b - tail), true
	}
	pair := lookup(compositions, a, b)
	r, n := utf8.DecodeRuneInString(pair)
	return r, n > 0
}

// NFC recomposes NFD. A surviving mark of the same or greater class blocks
// composition with the starter, while a composed mark does not.
func NFC(s string) string {
	out := make([]rune, 0, len(s))
	starter, previous := -1, 0
	for _, r := range NFD(s) {
		class := Combining(r)
		if starter >= 0 && (previous == 0 || previous < class) {
			if combined, ok := compose(out[starter], r); ok {
				out[starter] = combined
				continue
			}
		}
		if class == 0 {
			starter = len(out)
		}
		out = append(out, r)
		previous = class
	}
	return string(out)
}

// ExpansionCandidates returns all non-Hangul scalars changed by NFD or case
// folding in scalar order. Only these can expand in the path spelling index.
func ExpansionCandidates() string { return candidates }
