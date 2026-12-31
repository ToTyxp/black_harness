package worktree_occ

import "bbx-go/contracts/ports/worktree"

// CreateCowSandbox passes the selected worktree, including a linked child.
// Resolving it to the primary checkout here would verify the wrong revision.
func (e *WorktreeOccEngine) CreateCowSandbox(repo string) (worktree.CowHandle, func() error, error) {
	return CreateCowSandbox(repo, e.ConfigDir)
}
