package worktree_occ

import (
	"bytes"
	"cmp"
	"maps"
	"regexp"
	"slices"
	"strings"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

// A review reads immutable OIDs from one frozen checkout. Cache only that
// request's repeat queries and stop consulting Git after its first error.
type reviewGit struct {
	repo      string
	err       error
	exists    map[string]bool
	ancestors map[[2]string]bool
	bases     map[[2]string]string
}

func newReviewGit(repo string) *reviewGit {
	return &reviewGit{repo: repo, exists: map[string]bool{}, ancestors: map[[2]string]bool{}, bases: map[[2]string]string{}}
}

func (g *reviewGit) output(args ...string) (data []byte) {
	if g.err == nil {
		data, g.err = Output(g.repo, args...)
	}
	return
}

func (g *reviewGit) paths(revs ...string) (paths []string) {
	if g.err == nil {
		paths, g.err = DiffPaths(g.repo, revs...)
	}
	return
}

func (g *reviewGit) commitExists(oid string) bool {
	if _, known := g.exists[oid]; !known && g.err == nil {
		g.exists[oid], g.err = CommitExists(g.repo, oid)
	}
	return g.exists[oid]
}

func (g *reviewGit) ancestor(older, newer string) bool {
	key := [2]string{older, newer}
	if _, known := g.ancestors[key]; !known && g.err == nil {
		g.ancestors[key], g.err = Ancestor(g.repo, older, newer)
	}
	return g.ancestors[key]
}

func (g *reviewGit) optionalAncestor(older, newer string) bool {
	return g.commitExists(older) && g.commitExists(newer) && g.ancestor(older, newer)
}

func (g *reviewGit) uniqueBase(a, b string) string {
	key := [2]string{min(a, b), max(a, b)}
	if _, known := g.bases[key]; !known && g.err == nil {
		var result GitResult
		result, g.err = RunGit(g.repo, GitOptions{Unchecked: true}, "merge-base", "--all", a, b)
		bases := strings.Fields(string(result.Stdout))
		g.bases[key] = ""
		if result.ReturnCode == 0 && len(bases) == 1 {
			g.bases[key] = bases[0]
		}
	}
	return g.bases[key]
}

func (g *reviewGit) mergedExactly(older, newer, after string) bool {
	if g.err != nil {
		return false
	}
	var merged GitResult
	merged, g.err = MergeTree(g.repo, false, older, newer)
	return g.err == nil && merged.ReturnCode == 0 && (after == "" || bytes.Equal(merged.Stdout, g.output("rev-parse", after+"^{tree}")))
}

func reviewOverlap(a, b []string) bool {
	seen := map[string]bool{}
	for _, p := range a {
		seen[p] = true
	}
	for _, p := range b {
		if seen[p] {
			return true
		}
	}
	return false
}

func (g *reviewGit) reviewDiff(args ...string) []byte {
	return g.output(append([]string{"diff", "--no-ext-diff", "--no-renames", "--ignore-submodules=none", "-z"}, args...)...)
}

func (g *reviewGit) zeroOverlapSync(oldBase, oldHead, base, head string) bool {
	if oldBase == base || !g.optionalAncestor(oldBase, base) {
		return false
	}
	merged := ""
	if head != oldHead {
		parents := strings.Fields(string(g.output("rev-list", "--parents", "-n", "1", head)))
		if !slices.Equal(parents, []string{head, oldHead, base}) {
			return false
		}
		merged = head
	}
	previous, current := g.uniqueBase(oldBase, oldHead), g.uniqueBase(base, head)
	if previous == "" || current == "" || g.uniqueBase(oldHead, base) == "" {
		return false
	}
	prior := g.reviewDiff("--raw", "--no-abbrev", previous, oldHead, "--")
	rows := nulPaths(prior)
	var changed []string
	for i := 1; i < len(rows); i += 2 {
		changed = append(changed, rows[i])
	}
	upstream := nulPaths(g.reviewDiff("--name-only", oldBase+".."+base, "--"))
	if reviewOverlap(changed, upstream) || !g.mergedExactly(oldHead, base, merged) {
		return false
	}
	// Base advancement can change the reviewed delta, even after a clean merge.
	return bytes.Equal(prior, g.reviewDiff("--raw", "--no-abbrev", current, head, "--"))
}

func (g *reviewGit) childFacts(row worktree.MergedChildRecord) (worktree.MergedChildRecord, bool) {
	before, after, source := string(row.ParentBefore), string(row.ParentAfter), string(row.VerifiedSHA)
	if !g.ancestor(before, after) || !g.ancestor(source, after) {
		return row, false
	}
	base := g.uniqueBase(before, source)
	if base == "" {
		return row, false
	}
	files := g.paths(base, source)
	parents := []vocab.CommitOID{}
	if source != after {
		for _, oid := range strings.Fields(string(g.output("show", "-s", "--format=%P", after))) {
			parents = append(parents, vocab.CommitOID(oid))
		}
		if !slices.Equal(parents, []vocab.CommitOID{row.ParentBefore, row.VerifiedSHA}) || reviewOverlap(files, g.paths(base, before)) || !g.mergedExactly(before, source, after) {
			return row, false
		}
	}
	valid := (len(row.MergeParents) == 0 || slices.Equal(row.MergeParents, parents)) && (len(row.ChangedFiles) == 0 || slices.Equal(row.ChangedFiles, files))
	row.ChangedFiles, row.MergeParents = files, parents
	return row, valid
}

func (g *reviewGit) trunkFacts(rows []worktree.MergedChildRecord, base, head string, changed []string) ([]worktree.MergedChildRecord, bool, []string) {
	direct := map[string]bool{}
	if len(rows) == 0 {
		g.intervalPaths(base, base, head, direct)
		return rows, false, slices.Sorted(maps.Keys(direct))
	}
	children := slices.Clone(rows)
	tip := ""
	valid := true
	for i, row := range rows {
		before, after := string(row.ParentBefore), string(row.ParentAfter)
		proven := false
		if g.commitExists(before) && g.commitExists(after) && g.commitExists(string(row.VerifiedSHA)) {
			children[i], proven = g.childFacts(row)
		}
		valid = valid && proven
		if !valid {
			continue
		}
		if tip != "" && tip != before && !g.optionalAncestor(tip, before) {
			valid = false
		} else {
			g.intervalPaths(base, cmp.Or(tip, base), before, direct)
		}
		tip = after
	}
	if !valid || !g.optionalAncestor(tip, head) {
		return children, false, changed
	}
	g.intervalPaths(base, tip, head, direct)
	return children, true, slices.Sorted(maps.Keys(direct))
}

// An upstream sync and a later direct edit can cancel in the endpoint diff.
// Walk non-merge commits and retain all manual resolution paths.
func (g *reviewGit) intervalPaths(base, start, end string, direct map[string]bool) {
	if start == end {
		return
	}
	revisions := []string{end, "^" + start, "^" + base, "--"}
	names := g.output(append([]string{"log", "--format=", "--no-merges", "--name-only", "--no-ext-diff", "--no-renames", "--ignore-submodules=none", "-z"}, revisions...)...)
	for _, name := range nulPaths(names) {
		direct[name] = true
	}
	merges := g.output(append([]string{"rev-list", "--merges", "--parents"}, revisions...)...)
	for line := range strings.Lines(string(merges)) {
		fields := strings.Fields(line)
		commit, first, others := fields[0], fields[1], fields[2:]
		var upstream []string
		for _, parent := range others {
			if g.ancestor(parent, base) {
				upstream = append(upstream, parent)
			}
		}
		if len(others) == 1 && len(upstream) > 0 {
			common := g.uniqueBase(first, upstream[0])
			if common != "" && g.zeroOverlapSync(common, first, upstream[0], commit) {
				continue
			}
		}
		for _, path := range g.paths(first, commit) {
			direct[path] = true
		}
		for _, parent := range upstream {
			common := cmp.Or(g.uniqueBase(first, parent), first)
			for _, path := range g.paths(common, parent) {
				direct[path] = true
			}
		}
	}
}

var reviewMarker = regexp.MustCompile(`:\d+: leftover conflict marker$`)
var reviewWarning = regexp.MustCompile(`:\d+: `)

func reviewDiffCheck(repo, revisions string) (worktree.ReviewDiffCheck, error) {
	result, err := RunGit(repo, GitOptions{Unchecked: true, Env: map[string]string{"LC_ALL": "C"}}, "diff", "--check", "--no-ext-diff", "--no-color", revisions, "--")
	var check worktree.ReviewDiffCheck
	if err != nil {
		return check, err
	}
	if result.ReturnCode != 0 && result.ReturnCode != 2 {
		failure := vocab.NewError("git", "GIT_FAILED", cmp.Or(strings.TrimSpace(string(result.Stderr)), "diff --check"))
		failure.ExitCode = result.ReturnCode
		return check, failure
	}
	expectBody := false
	for _, line := range strings.Split(string(result.Stdout), "\n") {
		if expectBody && strings.HasPrefix(line, "+") {
			expectBody = false
			continue
		}
		expectBody = false
		if reviewMarker.MatchString(line) {
			check.ConflictMarkers = append(check.ConflictMarkers, line)
		} else if reviewWarning.MatchString(line) {
			check.WhitespaceWarnings = append(check.WhitespaceWarnings, line)
			expectBody = !strings.HasSuffix(line, ": new blank line at EOF.")
		}
	}
	return check, nil
}
