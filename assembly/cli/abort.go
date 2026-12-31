package cli

import (
	"time"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/worktree"
)

func HandleAbort(rt *container.RuntimeContainer, args grammar.Namespace) (map[string]any, int, error) {
	repo := Text(args, "repo")
	if err := CheckHostPaths(rt, "abort", map[string]any{"repo": repo}); err != nil {
		return nil, 0, err
	}
	started := time.Now()
	result, err := rt.OCC.AbortLease(repo, worktree.AbortLeaseOptions{
		Branch: Text(args, "branch"), LeaseID: Text(args, "lease_id"), Reason: Text(args, "reason"),
		ConfirmStopped: rt.ConfirmStopped,
	})
	if err != nil {
		return nil, 0, err
	}
	return leaseReceipt(rt, args, result, started)
}
