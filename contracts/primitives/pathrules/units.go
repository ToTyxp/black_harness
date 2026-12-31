package pathrules

import (
	"cmp"
	"slices"
	"strings"

	"bbx-go/contracts/primitives/pathrules/unicodecanon"
)

// A wildcard may consume multiple folded positions for one raw code point.
// Only expansions relevant to either pattern can improve the witness.
type unitIndex struct {
	all             []unit
	byFirst, byChar map[rune][]unit
	maxStep         int
}

type literals map[rune]bool

func (l literals) hits(s string) int {
	n := 0
	for _, r := range s {
		if l[r] {
			n++
		}
	}
	return n
}

func (t *spellingTable) relevant(a, b []rune) unitIndex {
	t.load()
	lits := literals{}
	hasQ := false
	for _, p := range [][]rune{a, b} {
		for _, r := range p {
			if r == '?' {
				hasQ = true
			} else if r != '*' {
				lits[r] = true
			}
		}
	}
	type anchor struct {
		char             rune
		pos, size, first int
	}
	one := map[anchor]unit{}
	units := map[string]unit{}
	for _, u := range t.entries {
		hits := lits.hits(u.folded)
		if hits >= 2 {
			units[u.folded] = u
		} else if hits == 1 && hasQ {
			for pos, r := range []rune(u.folded) {
				if lits[r] {
					key := anchor{r, pos, width(u.folded), u.first}
					if old, ok := one[key]; !ok || u.last < old.last || u.last == old.last && u.raw < old.raw {
						one[key] = u
					}
				}
			}
		}
	}
	for _, u := range one {
		units[u.folded] = u
	}
	if hasQ {
		for _, u := range []unit{{"ss", "ß", 1, 0, 0}, {"ffi", "ﬃ", 1, 0, 0}, {"α\u0313\u0300ι", "ᾂ", 1, 0, 240}} {
			if _, ok := units[u.folded]; !ok {
				units[u.folded] = u
			}
		}
	}
	addHangul(units, lits, hasQ)
	t.addReordered(units, lits, a, b)
	return indexUnits(units)
}

func indexUnits(units map[string]unit) unitIndex {
	idx := unitIndex{byFirst: map[rune][]unit{}, byChar: map[rune][]unit{}, maxStep: 1}
	for _, u := range units {
		idx.all = append(idx.all, u)
	}
	slices.SortFunc(idx.all, func(x, y unit) int { return cmp.Or(cmp.Compare(x.cost, y.cost), cmp.Compare(x.raw, y.raw)) })
	for _, u := range idx.all {
		first := []rune(u.folded)[0]
		idx.maxStep = max(idx.maxStep, width(u.folded))
		idx.byFirst[first] = append(idx.byFirst[first], u)
		seen := literals{}
		for _, r := range u.folded {
			if !seen[r] {
				idx.byChar[r] = append(idx.byChar[r], u)
				seen[r] = true
			}
		}
	}
	return idx
}

func addHangul(units map[string]unit, lits literals, hasQ bool) {
	var leads, vowels, tails []rune
	for r := range lits {
		switch {
		case r >= 0x1100 && r <= 0x1112:
			leads = append(leads, r)
		case r >= 0x1161 && r <= 0x1175:
			vowels = append(vowels, r)
		case r >= 0x11a8 && r <= 0x11c2:
			tails = append(tails, r)
		}
	}
	if len(leads)+len(vowels)+len(tails) == 0 {
		return
	}
	if len(leads) == 0 {
		leads = []rune{0x1100}
	}
	if len(vowels) == 0 {
		vowels = []rune{0x1161}
	}
	tails = append(tails, 0)
	for _, lead := range leads {
		for _, vowel := range vowels {
			for _, tail := range tails {
				parts := []rune{lead, vowel}
				if tail != 0 {
					parts = append(parts, tail)
				}
				f := string(parts)
				if hasQ || lits.hits(f) >= 2 {
					units[f] = unit{f, hangulSyllable(parts), 1, 0, 0}
				}
			}
		}
	}
}

func record(units map[string]unit, folded, raw string) {
	if old, ok := units[folded]; !ok || shorter(raw, old.raw) {
		units[folded] = newUnit(folded, raw)
	}
}

func (t *spellingTable) addReordered(units map[string]unit, lits literals, patterns ...[]rune) {
	var low []rune
	for r := range lits {
		if cc := unicodecanon.Combining(r); cc > 0 && cc < 240 {
			low = append(low, r)
		}
	}
	if len(low) == 0 {
		return
	}
	byBase := map[rune][]unit{}
	for _, u := range t.entries {
		if u.last == 0 {
			continue
		}
		base := []rune(u.folded)[0]
		byBase[base] = append(byBase[base], u)
		if lits.hits(u.folded) > 0 {
			for _, mark := range low {
				if unicodecanon.Combining(mark) < u.last {
					raw := u.raw + string(mark)
					if f := Fold(raw); lits.hits(f) >= 3 {
						record(units, f, raw)
					}
				}
			}
		}
	}
	for _, p := range patterns {
		for i := 0; i < len(p); {
			end := i + 1
			for end < len(p) && unicodecanon.Combining(p[end]) > 0 {
				end++
			}
			if end-i >= 3 {
				run := string(p[i:end])
				for _, u := range byBase[p[i]] {
					if width(u.folded) < end-i {
						rest := string(p[i+1 : end])
						for _, mark := range []rune(u.folded)[1:] {
							rest = strings.Replace(rest, string(mark), "", 1)
						}
						if raw := u.raw + rest; width(raw) < end-i && Fold(raw) == run {
							record(units, run, raw)
						}
					}
				}
			}
			i = end
		}
	}
}

func wildcardToken(r rune) bool { return r == '*' || r == '?' }

func (idx unitIndex) selectUnits(a, b []rune, i, j int) []unit {
	x, y := a[i], b[j]
	if !wildcardToken(x) {
		if !wildcardToken(y) && x != y {
			return nil
		}
		return idx.byFirst[x]
	}
	if !wildcardToken(y) {
		return idx.byFirst[y]
	}
	if x != '*' || y != '*' {
		return idx.all
	}
	var nx, ny rune
	if i+1 < len(a) {
		nx = a[i+1]
	}
	if j+1 < len(b) {
		ny = b[j+1]
	}
	if nx != 0 && ny != 0 && nx != ny {
		out := slices.Clone(idx.byChar[nx])
		for _, u := range idx.byChar[ny] {
			if !strings.ContainsRune(u.folded, nx) {
				out = append(out, u)
			}
		}
		return out
	}
	return idx.byChar[cmp.Or(nx, ny)]
}
