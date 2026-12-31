package worktree_occ

import (
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/runtimeenv"
)

func NewWorktreeOccEngine(turn worktree.WorkerTurnCallable, opts EngineOptions) *WorktreeOccEngine {
	config := opts.ConfigDir
	if config == "" {
		config = runtimeenv.ResolveConfigDir(nil)
	}
	e := &WorktreeOccEngine{
		ConfigDir: runtimeenv.ResolvePath(config), Fence: opts.Fence,
		ValidateVerifyCommand: opts.ValidateVerifyCommand, ActiveCOWPaths: opts.ActiveCOWPaths,
		WriteUserOutput: opts.WriteUserOutput,
	}
	e.Rounds = NewSliceRounds(turn, opts.WorkerEvents, e.BindLease, e.ConfigDir, e.Fence)
	return e
}

func (e *WorktreeOccEngine) PrimaryWorktree(repo string) (string, error) {
	return runtimeenv.ResolvePrimaryWorktree(repo)
}
