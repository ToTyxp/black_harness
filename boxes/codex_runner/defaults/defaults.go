// Package defaults owns the runner's private timing and catalog limits.
package defaults

import (
	"time"

	"bbx-go/contracts/ports/runner"
)

const (
	ControlTimeout         = 2 * time.Second
	DrainTimeout           = runner.DefaultDrainTimeoutSec * time.Second
	CancelPoll             = 100 * time.Millisecond
	PoolLockPoll           = 50 * time.Millisecond
	PoolRequestTimeout     = 5 * time.Second
	PoolIdleTimeout        = 30 * time.Minute
	PoolIdlePoll           = 500 * time.Millisecond
	ProxyConnectTimeout    = time.Second
	AppRPCTimeout          = 20 * time.Second
	ProcessShutdownTimeout = 3 * time.Second
	ModelCatalogMaxPages   = 5
	ModelCatalogPageSize   = 100
)
