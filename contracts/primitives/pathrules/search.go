package pathrules

import (
	"bbx-go/contracts/primitives/pathrules/unicodecanon"
)

// The product automaton tracks both folded pattern offsets. A non-negative
// tag is the last combining class. Temporary negative tags separate invalid
// leaves from valid prefixes reaching the same pattern offsets.
const (
	emptyLeaf  = -1
	dotLeaf    = -2
	parentLeaf = -3
)

type state struct{ i, j, tag int }
type word struct {
	length int
	raw    string
}
type frontier map[state]word

type search struct {
	a, b       []rune
	remA, remB []int
	idx        unitIndex
	buckets    []frontier
	best       map[state]int
}

func patternRunes(pattern string) ([]rune, []int) {
	var p []rune
	for _, r := range pattern {
		if r != '*' || len(p) == 0 || p[len(p)-1] != '*' {
			p = append(p, r)
		}
	}
	remaining := make([]int, len(p)+1)
	for i := len(p) - 1; i >= 0; i-- {
		remaining[i] = remaining[i+1]
		if p[i] != '*' {
			remaining[i]++
		}
	}
	return p, remaining
}

func (s *search) better(node state, w word) bool {
	limit, seen := s.best[node]
	return w.length <= maxFoldedPart && (!seen || w.length < limit)
}

func (f frontier) improve(node state, w word) bool {
	old, found := f[node]
	if found && (old.length < w.length || old.length == w.length && old.raw <= w.raw) {
		return false
	}
	f[node] = w
	return true
}

func (s *search) closeStars(current frontier) {
	queue := make([]state, 0, len(current))
	for node := range current {
		queue = append(queue, node)
	}
	for len(queue) > 0 {
		node := queue[0]
		queue = queue[1:]
		w := current[node]
		add := func(n state) {
			if s.better(n, w) && current.improve(n, w) {
				queue = append(queue, n)
			}
		}
		if node.i < len(s.a) && s.a[node.i] == '*' {
			add(state{node.i + 1, node.j, node.tag})
		}
		if node.j < len(s.b) && s.b[node.j] == '*' {
			add(state{node.i, node.j + 1, node.tag})
		}
	}
}

func stepPattern(pattern []rune, start int, text string) offsets {
	at := offsets{start: true}
	for _, ch := range text {
		next := offsets{}
		for i := range at {
			for i < len(pattern) && pattern[i] == '*' {
				next[i] = true
				i++
			}
			if i < len(pattern) && (pattern[i] == '?' || pattern[i] == ch) {
				next[i+1] = true
			}
		}
		if len(next) == 0 {
			return nil
		}
		at = next
	}
	return at
}

func (s *search) remaining(n state) int { return max(s.remA[n.i], s.remB[n.j]) }

func (s *search) push(rawLen int, n state, w word) {
	if s.better(n, w) && w.length+s.remaining(n) <= maxFoldedPart {
		s.buckets[rawLen].improve(n, w)
	}
}

func compatibleOrder(end, start int) bool { return start == 0 || end <= start }

func (s *search) expand(n state, w word, rlen int) {
	x, y := s.a[n.i], s.b[n.j]
	if x == y || wildcardToken(x) || wildcardToken(y) {
		ch := 'a'
		if !wildcardToken(x) {
			ch = x
		} else if !wildcardToken(y) {
			ch = y
		}
		cc := unicodecanon.Combining(ch)
		if compatibleOrder(n.tag, cc) {
			raw := w.raw + string(ch)
			next := state{n.i, n.j, cc}
			if x != '*' {
				next.i++
			}
			if y != '*' {
				next.j++
			}
			switch raw {
			case ".":
				next.tag = dotLeaf
			case "..":
				next.tag = parentLeaf
			}
			s.push(rlen+1, next, word{w.length + 1, raw})
		}
	}
	if len(s.idx.all) == 0 {
		return
	}
	for _, u := range s.idx.selectUnits(s.a, s.b, n.i, n.j) {
		size := w.length + width(u.folded)
		if rlen+u.cost >= len(s.buckets) || size > maxFoldedPart || !compatibleOrder(n.tag, u.first) {
			continue
		}
		left := stepPattern(s.a, n.i, u.folded)
		if len(left) == 0 {
			continue
		}
		right := stepPattern(s.b, n.j, u.folded)
		for i := range left {
			for j := range right {
				if i != n.i || j != n.j {
					s.push(rlen+u.cost, state{i, j, u.last}, word{size, w.raw + u.raw})
				}
			}
		}
	}
}

// BFS minimizes raw length. At equal pattern offsets and combining class,
// a longer folded prefix cannot permit any additional suffix.
func (t *spellingTable) commonLeaf(left, right string, maxRaw int) string {
	if maxRaw < 1 {
		return ""
	}
	a, remA := patternRunes(left)
	b, remB := patternRunes(right)
	if string(a) > string(b) {
		a, b = b, a
		remA, remB = remB, remA
	}
	s := search{a, b, remA, remB, t.relevant(a, b), make([]frontier, maxRaw+1), map[state]int{}}
	for i := range s.buckets {
		s.buckets[i] = frontier{}
	}
	s.buckets[0][state{0, 0, emptyLeaf}] = word{}
	for rlen, current := range s.buckets {
		s.buckets[rlen] = nil
		if len(current) == 0 {
			continue
		}
		s.closeStars(current)
		found := ""
		for n, w := range current {
			if !s.better(n, w) {
				continue
			}
			s.best[n] = w.length
			if n.i == len(a) && n.j == len(b) && n.tag >= 0 {
				if found == "" || w.raw < found {
					found = w.raw
				}
			} else if found == "" && rlen < maxRaw && n.i < len(a) && n.j < len(b) {
				minLeft := s.remaining(n)
				if minLeft <= (maxRaw-rlen)*s.idx.maxStep && w.length+minLeft <= maxFoldedPart {
					s.expand(n, w, rlen)
				}
			}
		}
		if found != "" {
			return found
		}
	}
	return ""
}
