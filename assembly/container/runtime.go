package container

import (
	"errors"
	"io/fs"

	"bbx-go/assembly/confirmation"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/lead"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/ports/review"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

// RuntimeOptions selects the paths for a single construction, never process defaults.
type RuntimeOptions struct {
	ConfigDir, LogDir, HooksDir, SnapshotRoot string
	ReviewBranch                              string
	Done                                      <-chan struct{}
	Dialog                                    confirmation.Dialog
}

// RuntimeContainer is assembled per invocation. Only the composition root
// binds implementations. All other consumers receive the public capabilities.
type RuntimeContainer struct {
	RuntimeOptions
	Guard        guard.SecurityGuardPort
	Ledger       ledger.FactLedgerPort
	Runner       runner.CodexRunnerPort
	OCC          worktree.WorktreeOccPort
	Review       review.ReviewPort
	Relay        lead.LeadPort
	ConfirmMerge func(worktree.MergeConfirmation) (bool, error)
}

func (rt *RuntimeContainer) MergeMain(repo, branch, verifiedSHA string, cleanup bool, confirm func(worktree.MergeConfirmation) (bool, error)) (worktree.MergeReceipt, error) {
	receipt, err := rt.OCC.MergeMain(repo, branch, verifiedSHA, cleanup, confirm)
	if err == nil && cleanup {
		rt.CleanupMergedTrunk(repo, receipt)
	}
	return receipt, err
}

// A successful merge remains committed even if cleanup fails.
func (rt *RuntimeContainer) CleanupMergedTrunk(repo string, receipt worktree.MergeReceipt) {
	if _, err := rt.OCC.GC(repo, true, []string{receipt.InstanceID}); err != nil {
		event := ledger.NewFactEventInput("bbx_cli", "other_tool", 1)
		event.IsAnomaly = true
		event.AnomalyType = "TOOL_EXEC_ERROR"
		event.Repo = repo
		event.RawDiag = "merge cleanup failed: " + errorClass(err)
		_, _ = SafeAppendEvent(rt.Ledger, event)
	}
}

// Keep user paths and private diagnostics out of the public cleanup message.
func errorClass(err error) string {
	var domain *vocab.BbxError
	var pathErr *fs.PathError
	switch {
	case errors.Is(err, fs.ErrPermission):
		return "PermissionError"
	case errors.Is(err, fs.ErrNotExist):
		return "FileNotFoundError"
	case errors.As(err, &domain):
		return "BbxError"
	case errors.As(err, &pathErr):
		return "OSError"
	default:
		return "RuntimeError"
	}
}
