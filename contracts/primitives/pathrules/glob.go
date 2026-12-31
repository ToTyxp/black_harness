package pathrules

import (
	"strings"

	"bbx-go/contracts/primitives/pathrules/unicodecanon"
)

type token struct {
	ch    rune
	class *charClass
}

type charClass struct {
	negate  bool
	members map[string]bool
	ranges  [][2]string
}

func (c charClass) accepts(unit string) bool {
	if c.members[unit] {
		return !c.negate
	}
	for _, pair := range c.ranges {
		if pair[0] <= unit && unit <= pair[1] {
			return !c.negate
		}
	}
	return c.negate
}

// Parse character ranges before folding. Each member, including ß, is one unit.
func parseClass(pattern []rune) (*charClass, int) {
	start := 1
	negate := start < len(pattern) && pattern[start] == '!'
	if negate {
		start++
	}
	end := start
	if end < len(pattern) && pattern[end] == ']' {
		end++
	}
	for end < len(pattern) && pattern[end] != ']' {
		end++
	}
	if end == len(pattern) {
		return nil, 0
	}
	c := &charClass{negate: negate, members: make(map[string]bool)}
	for start < end {
		if start+2 < end && pattern[start+1] == '-' {
			c.ranges = append(c.ranges, [2]string{Fold(string(pattern[start])), Fold(string(pattern[start+2]))})
			start += 3
		} else {
			c.members[Fold(string(pattern[start]))] = true
			start++
		}
	}
	return c, end + 1
}

func tokenize(pattern string, protection bool) ([]token, bool) {
	chars := []rune(unicodecanon.NFC(pattern))
	needUnits := false
	var tokens []token
	for len(chars) > 0 {
		if chars[0] == '[' {
			if c, n := parseClass(chars); c != nil {
				tokens = append(tokens, token{class: c})
				needUnits = true
				chars = chars[n:]
				continue
			}
		}
		needUnits = needUnits || protection && chars[0] == '?'
		for _, r := range Fold(string(chars[0])) {
			tokens = append(tokens, token{ch: r})
		}
		chars = chars[1:]
	}
	return tokens, needUnits
}

type offsets map[int]bool

func (o offsets) extend(limit int) {
	first := limit
	for i := range o {
		first = min(first, i)
	}
	for i := first; i <= limit; i++ {
		o[i] = true
	}
}

// Track every reachable folded offset. In protection mode '?' can advance
// by either one folded code point or one complete canonical spelling.
func wildcard(text string, tokens []token, units map[int]string, protection bool) bool {
	chars := []rune(text)
	at := offsets{0: true}
	for _, tok := range tokens {
		if tok.ch == '*' {
			at.extend(len(chars))
			continue
		}
		next := offsets{}
		for i := range at {
			unit := units[i]
			if tok.class != nil {
				if unit != "" && tok.class.accepts(unit) {
					next[i+width(unit)] = true
				}
				continue
			}
			if i < len(chars) && (tok.ch == '?' || chars[i] == tok.ch) {
				next[i+1] = true
			}
			if protection && tok.ch == '?' && unit != "" {
				next[i+width(unit)] = true
			}
		}
		if len(next) == 0 {
			return false
		}
		at = next
	}
	return at[len(chars)]
}

func component(value, pattern string, protection bool) bool {
	text := Fold(value)
	if text == Fold(pattern) {
		return true
	}
	tokens, needUnits := tokenize(pattern, protection)
	var units map[int]string
	if needUnits {
		units = make(map[int]string)
		pos := 0
		for _, r := range unicodecanon.NFC(value) {
			unit := Fold(string(r))
			units[pos] = unit
			pos += width(unit)
		}
	}
	return wildcard(text, tokens, units, protection)
}

func Matches(path, pattern string, protection bool) bool {
	parts := strings.Split(path, "/")
	at := offsets{0: true}
	for p := range strings.SplitSeq(pattern, "/") {
		if p == "**" {
			at.extend(len(parts))
			continue
		}
		next := offsets{}
		for i := range at {
			if i < len(parts) && component(parts[i], p, protection) {
				next[i+1] = true
			}
		}
		if len(next) == 0 {
			return false
		}
		at = next
	}
	return at[len(parts)]
}

func EscapeProtectBrackets(pattern string) string { return strings.ReplaceAll(pattern, "[", "[[]") }

func MatchesPathGlobs(path string, patterns []string) (bool, error) {
	if _, err := RepoPath(path); err != nil {
		return false, err
	}
	normalized, err := ScopePatterns(patterns)
	if err != nil {
		return false, err
	}
	for _, p := range normalized {
		if Matches(path, p, true) {
			return true, nil
		}
	}
	return false, nil
}
