// Package confirmation binds a host's operation prompt to the OCC merge decision.
package confirmation

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"time"

	"bbx-go/assembly/defaults"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

type Decision string

const (
	Approved       Decision = "approved"
	Denied         Decision = "denied"
	Timeout        Decision = "timeout"
	Unavailable    Decision = "unavailable"
	dialogGraceSec          = 5
)

// Dialog must honor the context deadline. Any transport failure or nonzero
// host exit is an error, even if the host produced a positive reply.
type Dialog func(ctx context.Context, message string, timeoutSec int) (string, error)

func (d Dialog) ConfirmOperation(message string) Decision {
	if d == nil {
		return Unavailable
	}
	ctx, cancel := context.WithTimeout(context.Background(), (defaults.ConfirmTimeoutSec+dialogGraceSec)*time.Second)
	defer cancel()
	raw, err := d(ctx, message, defaults.ConfirmTimeoutSec)
	if errors.Is(err, context.DeadlineExceeded) || ctx.Err() == context.DeadlineExceeded {
		return Timeout
	}
	if err != nil {
		return Unavailable
	}
	decision := Decision(strings.TrimSpace(raw))
	switch decision {
	case Approved, Denied, Timeout, Unavailable:
		return decision
	}
	return Unavailable
}

func message(request worktree.MergeConfirmation) string {
	cleanup := "保留分支工作树"
	if request.Cleanup {
		cleanup = "合入后清理分支工作树"
	}
	text := fmt.Sprintf("确认将 %s 合入 main？\n\n仓库　%s\n基准　%s\n受审提交　%s\n改动　%s\n%s",
		request.Branch, request.Repo, request.BaseSHA, request.VerifiedSHA, request.DiffStat, cleanup)
	if len(request.HotspotAdvisories) > 0 {
		text += "\n\n体量提示（非阻断）：\n• " + strings.Join(request.HotspotAdvisories, "\n• ")
	}
	return text
}

func (d Dialog) ConfirmMerge(request worktree.MergeConfirmation) (bool, error) {
	decision := d.ConfirmOperation(message(request))
	if decision != Approved {
		failure := vocab.NewError("merge", "MERGE_CONFIRMATION_REQUIRED", request.Branch)
		failure.Details = map[string]any{"reason": string(decision)}
		return false, failure
	}
	return true, nil
}
