package worktree_occ

import (
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

// WorktreeOccEngine receives only the worker, gate and output capabilities
// that OCC uses. Configuration is fixed for the lifetime of the engine.
type WorktreeOccEngine struct {
	ConfigDir             string
	Rounds                *SliceRounds
	Fence                 worktree.GitFenceCallable
	ValidateVerifyCommand func(command, cwd string) (*string, error)
	ActiveCOWPaths        func() ([]string, error)
	WriteUserOutput       func(path, content, phase string) error
}

type EngineOptions struct {
	ConfigDir             string
	HooksDir              string
	WorkerEvents          *worktree.WorkerEvents
	Fence                 worktree.GitFenceCallable
	ValidateVerifyCommand func(command, cwd string) (*string, error)
	ActiveCOWPaths        func() ([]string, error)
	WriteUserOutput       func(path, content, phase string) error
}

func (e *WorktreeOccEngine) repository(repo string) (string, *State, error) {
	return Repository(repo, e.ConfigDir)
}

func (e *WorktreeOccEngine) CheckBudget(contract worktree.BranchContract, model, effort *string, attempts vocab.Integer) error {
	return CheckBudget(contract, model, effort, attempts)
}

func (e *WorktreeOccEngine) BranchConfigure(repo, branch string, contract worktree.BranchContract, options worktree.BranchConfigureOptions) (worktree.BranchInstanceSnapshot, error) {
	repo, state, err := e.repository(repo)
	if err != nil {
		return worktree.BranchInstanceSnapshot{}, err
	}
	target, err := ChildRef(branch)
	if err != nil {
		return worktree.BranchInstanceSnapshot{}, err
	}
	return BranchConfigure(repo, state, target, contract, options)
}

func (e *WorktreeOccEngine) ActiveBranch(repo, branch string) (worktree.BranchInstanceSnapshot, error) {
	repo, state, err := e.repository(repo)
	if err != nil {
		return worktree.BranchInstanceSnapshot{}, err
	}
	target, err := ChildRef(branch)
	if err != nil {
		return worktree.BranchInstanceSnapshot{}, err
	}
	return ActiveBranch(repo, state, target)
}

func (e *WorktreeOccEngine) Status(repo string, options worktree.StatusOptions) (map[string]any, error) {
	repo, state, err := e.repository(repo)
	if err != nil {
		return nil, err
	}
	history := options.IncludeHistory == nil || *options.IncludeHistory
	if options.RunID != nil {
		return RunStatus(state, *options.RunID, options.SliceID, history)
	}
	if options.SliceID != nil {
		return nil, vocab.NewError("status", "RUN_REQUIRED", "A slice ID requires a run ID")
	}
	return RepositoryStatus(repo, state, options.Branch, history)
}

func (e *WorktreeOccEngine) ResolveChildWorktree(repo, branch string) (*guard.BranchWorktreeStatus, error) {
	repo, state, err := e.repository(repo)
	if err != nil {
		return nil, nil
	}
	return resolveChildWorktree(repo, state, branch), nil
}

func (e *WorktreeOccEngine) RunMatchesBranch(repo, runID, branch string, protect []string, patch *worktree.SlicePatch) (bool, error) {
	_, state, err := e.repository(repo)
	if err != nil {
		return false, nil
	}
	return runMatchesBranch(state, runID, branch, protect, patch), nil
}

var _ guard.BranchBindingLookup = (*WorktreeOccEngine)(nil)
