package pathrules

import (
	"cmp"
	"slices"
	"strings"

	"bbx-go/contracts/primitives/pathrules/unicodecanon"
)

// WriteScopesOverlap returns the shortest conflicting file or directory
// prefix. No valid shared spelling is represented by the empty string.
func WriteScopesOverlap(left, right Scope) (string, error) {
	if err := checkProduct(left, right); err != nil {
		return "", err
	}
	if err := checkProduct(right, left); err != nil {
		return "", err
	}
	var table spellingTable
	best := ""
	for _, a := range left {
		for _, b := range right {
			atoms := [2]ScopeAtom{a, b}
			raw := table.conflict(a, b)
			if raw != "" {
				witness := table.validate(raw, atoms)
				if witness != "" && (best == "" || shorter(witness, best)) {
					best = witness
				}
			}
		}
	}
	return best, nil
}

func shorter(a, b string) bool {
	return width(a) < width(b) || width(a) == width(b) && a < b
}

func (t *spellingTable) conflict(a, b ScopeAtom) string {
	if len(a.dirs) > len(b.dirs) {
		a, b = b, a
	}
	n := len(a.dirs)
	if !slices.Equal(a.dirs, b.dirs[:n]) {
		return ""
	}
	if n < len(b.dirs) {
		prefix := b.dirs[:n+1]
		if a.hit(prefix) {
			return strings.Join(prefix, "/")
		}
		return ""
	}
	if n == 0 {
		if a.leaf == "" || b.leaf == "" || a.leaf == b.leaf {
			return cmp.Or(a.leaf, b.leaf, "a")
		}
		return ""
	}
	for _, pair := range [][2]ScopeAtom{{a, b}, {b, a}} {
		exact, other := pair[0], pair[1]
		if exact.leaf != "" && !exact.wildcard() {
			parts := append(slices.Clone(exact.dirs), exact.leaf)
			if other.hit(parts) {
				return strings.Join(parts, "/")
			}
			return ""
		}
	}
	prefix := t.spell(a.dirs, [2]ScopeAtom{a, b})
	leaf := t.commonLeaf(cmp.Or(a.leaf, "*"), cmp.Or(b.leaf, "*"), min(maxPart, maxPath-width(prefix)-1))
	if leaf == "" {
		return ""
	}
	return prefix + "/" + leaf
}

func (t *spellingTable) spell(parts []string, atoms [2]ScopeAtom) string {
	out := make([]string, len(parts))
	for i, part := range parts {
		best := part
		options := []string{unicodecanon.NFC(part), t.shortest(part)}
		for _, atom := range atoms {
			if i < len(atom.rawDirs) {
				options = append(options, atom.rawDirs[i])
			} else if i == len(atom.dirs) && atom.rawLeaf != "" {
				options = append(options, atom.rawLeaf)
			}
		}
		for _, s := range options {
			if Fold(s) == part && (width(s) < width(best) || best != part && shorter(s, best)) {
				best = s
			}
		}
		out[i] = best
	}
	return strings.Join(out, "/")
}

func isWitness(path string, atoms [2]ScopeAtom) bool {
	if !validRepoPath(path) {
		return false
	}
	parts := strings.Split(Fold(path), "/")
	for _, atom := range atoms {
		if !atom.hit(parts) && (len(parts) > len(atom.dirs) || !slices.Equal(atom.dirs[:len(parts)], parts)) {
			return false
		}
	}
	return true
}

func (t *spellingTable) validate(path string, atoms [2]ScopeAtom) string {
	for _, candidate := range []string{path, unicodecanon.NFC(path)} {
		if isWitness(candidate, atoms) {
			return candidate
		}
	}
	parts := strings.Split(path, "/")
	for _, part := range parts {
		if width(part) > maxFoldedPart {
			return ""
		}
	}
	if candidate := t.spell(parts, atoms); isWitness(candidate, atoms) {
		return candidate
	}
	return ""
}
