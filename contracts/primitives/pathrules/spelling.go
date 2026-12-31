package pathrules

import (
	"slices"

	"bbx-go/contracts/primitives/pathrules/unicodecanon"
)

type unit struct {
	folded, raw       string
	cost, first, last int
}

func newUnit(folded, raw string) unit {
	nfd := []rune(unicodecanon.NFD(raw))
	return unit{folded, raw, width(raw), unicodecanon.Combining(nfd[0]), unicodecanon.Combining(nfd[len(nfd)-1])}
}

type spellingTable struct {
	entries []unit
	inverse map[string]string
	widths  []int
}

// Non-Hangul expansions can have multiple raw spellings. Prefer the
// canonical composition, otherwise keep the first code point in order.
func (t *spellingTable) load() {
	if t.inverse != nil {
		return
	}
	t.inverse = map[string]string{}
	for _, r := range unicodecanon.ExpansionCandidates() {
		raw := string(r)
		folded := Fold(raw)
		if width(folded) > 1 && (t.inverse[folded] == "" || raw == unicodecanon.NFC(folded)) {
			t.inverse[folded] = raw
		}
	}
	for f, raw := range t.inverse {
		t.entries = append(t.entries, newUnit(f, raw))
		if w := width(f); !slices.Contains(t.widths, w) {
			t.widths = append(t.widths, w)
		}
	}
}

func hangulSyllable(parts []rune) string {
	lead, vowel := parts[0]-0x1100, parts[1]-0x1161
	if lead < 0 || lead >= 19 || vowel < 0 || vowel >= 21 {
		return ""
	}
	var tail rune
	if len(parts) == 3 {
		tail = parts[2] - 0x11a7
		if tail < 1 || tail >= 28 {
			return ""
		}
	}
	return string(0xac00 + (lead*21+vowel)*28 + tail)
}

// Segment a folded component at minimum cost in raw code points.
func (t *spellingTable) shortest(part string) string {
	t.load()
	runes := []rune(part)
	best := make([]string, len(runes)+1)
	for i, ch := range runes {
		end := i + 1
		word := best[i] + string(ch)
		for _, w := range []int{2, 3} {
			if w <= end {
				if h := hangulSyllable(runes[end-w : end]); h != "" && shorter(best[end-w]+h, word) {
					word = best[end-w] + h
				}
			}
		}
		for _, w := range t.widths {
			if w <= end {
				if s := t.inverse[string(runes[end-w:end])]; s != "" && shorter(best[end-w]+s, word) {
					word = best[end-w] + s
				}
			}
		}
		best[end] = word
	}
	return best[len(runes)]
}
