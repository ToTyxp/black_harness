// Package defaults binds the shared policy limits used by runtime entry points.
package defaults

import (
	"time"

	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/cli/receipt"
)

const (
	MCPOutputLimitBytes  = receipt.MCPOutputLimitBytes
	MCPPreviewBytes      = receipt.MCPPreviewBytes
	StatusRecentLimit    = 5
	HookTimeoutSec       = 10
	ConfirmTimeoutSec    = 90
	CodexGuardTimeoutSec = ConfirmTimeoutSec + 20
	OCCWritersLock       = ".occ-writers.lock"
	ReleaseCheckTimeout  = 15 * time.Second
	WriterDrainTimeout   = 15 * time.Second
	WriterDrainPoll      = 100 * time.Millisecond
)

func MCPTimeouts() mcp.Timeouts { return mcp.DefaultTimeouts() }
