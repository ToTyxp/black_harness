package securityguard

import (
	"os"
	"path/filepath"
	"slices"
	"strings"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func unsafeSessionLink(path string) bool {
	info, err := os.Lstat(path)
	return !os.IsNotExist(err) && (err != nil || info.Mode()&os.ModeSymlink != 0)
}

// A HOME alias may have two spellings, but the relative session identifier
// must agree and no link within the session hierarchy may redirect writes.
func sessionScratch(req guard.HostToolRequest, home string, requireBinding bool) []string {
	cid := req.ConversationID
	if requireBinding && (cid == "" || req.TranscriptPath == "") {
		return nil
	}
	bases := slices.Compact([]string{home, runtimeenv.ResolvePath(home)})
	var brains []string
	for _, base := range bases {
		brains = append(brains, runtimeenv.ExpandHostUser(WorkerReadonlyRoots()[0], base))
	}
	if transcript := req.TranscriptPath; transcript != "" {
		var parts []string
		for _, brain := range brains {
			if suffix, ok := strings.CutPrefix(transcript, brain+"/"); ok {
				parts = pathParts(suffix)
				break
			}
		}
		if len(parts) < 2 || slices.Contains(parts, "..") || parts[1] == "scratch" || cid != "" && cid != parts[0] {
			return nil
		}
		cid = parts[0]
		for path := transcript; !slices.Contains(bases, path) && path != filepath.Dir(path); path = filepath.Dir(path) {
			if unsafeSessionLink(path) {
				return nil
			}
		}
	}
	if cid == "" || strings.ContainsAny(cid, "/\x00") || strings.HasPrefix(cid, ".") {
		return nil
	}
	var roots []string
	for _, brain := range brains {
		session := filepath.Join(brain, cid)
		scratch := filepath.Join(session, "scratch")
		if info, err := os.Lstat(session); err == nil && info.IsDir() && !unsafeSessionLink(scratch) {
			roots = append(roots, scratch)
		}
	}
	return roots
}

func strictChildOfAny(raw string, roots []string) bool {
	for _, root := range roots {
		if filepath.IsAbs(root) && runtimeenv.ResolvePath(root) != "/" {
			if ok, err := StrictChild(raw, root); err == nil && ok {
				return true
			}
		}
	}
	return false
}

func outputInsideManaged(raw, repo, child string) (bool, error) {
	check := []string{repo}
	if parent := filepath.Dir(child); filepath.Base(parent) == vocab.ChildWorktreesDir {
		check = append(check, parent)
	}
	for _, root := range check {
		if hit, err := TouchesProtectedGlobs(raw, root, []string{"**"}); err != nil || hit {
			return hit, err
		}
	}
	return TouchesWorktreeRoot(raw)
}

func execOutDenial(output string, lock guard.SubagentLock, status guard.BranchWorktreeStatus, req guard.HostToolRequest, cwd string, paths ProtectedPaths, allowChild bool) (string, error) {
	if strings.TrimSpace(output) == "" {
		return "BBX output requires an explicit file path.", nil
	}
	raw, err := Absolute(output, cwd, paths.Home)
	if err != nil {
		return "", err
	}
	scratch := strictChildOfAny(raw, sessionScratch(req, paths.Home, false))
	write := !scratch
	if hit, err := paths.Touches(raw, TouchOptions{IncludeAncestors: true, Write: &write, GitAdmin: true}); hit || err != nil {
		return "BBX output touches a protected path.", err
	}
	hit, err := paths.TouchesSliceWorktree(raw, false)
	if !hit && err == nil {
		hit, err = TouchesNamedSlice(raw)
	}
	if hit || err != nil {
		return SliceWorktreeWriteDeny, err
	}
	if status.Registered {
		inside, err := StrictChild(raw, status.ChildWT)
		if err != nil || inside && !allowChild {
			return reviewOutside, err
		}
		if inside {
			scope, err := writeScope(lock, status)
			if err != nil {
				return "", err
			}
			if reason, err := scope.Denial(raw, status.ChildWT, false); reason != "" || err != nil {
				return "BBX output touches a path protected by the branch lock.", err
			}
			return "", nil
		}
	}
	if lock.Role == guard.RoleDeputy {
		return "Deputy output must remain inside the delegated worktree.", nil
	}
	if hit, err := outputInsideManaged(raw, lock.Repo, status.ChildWT); hit || err != nil {
		return "BBX output is outside the bound branch worktree.", err
	}
	if scratch || strictChildOfAny(raw, []string{"/tmp", "/private/tmp", os.Getenv("TMPDIR")}) {
		return "", nil
	}
	return "BBX output must target the bound branch worktree or trusted scratch space.", nil
}
