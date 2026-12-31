package worktree_occ

import (
	"bbx-go/contracts/policies/reviewpolicy"
	"bbx-go/contracts/ports/worktree"
)

// VerifyCheckout uses the same configured gate slots as the remaining OCC operations.
func (e *WorktreeOccEngine) VerifyCheckout(checkout, command string, policy *reviewpolicy.GateExecutionPolicy) (worktree.VerifyResult, error) {
	return VerifyCheckout(checkout, command, policy, e.ConfigDir)
}
