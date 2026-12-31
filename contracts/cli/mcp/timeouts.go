package mcp

import (
	"fmt"
	"math"

	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/policies/reviewpolicy"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
)

const (
	bridgeHeadroomSec    = 30
	hostHeadroomSec      = 30
	childTermHeadroomSec = 4
	shutdownHeadroomSec  = 5
	ioPollSec            = 0.1
)

// Zero MaxContextRounds disables the multi-round budget. A nil Gate limits
// the serial path to verification alone.
type TimeoutOptions struct {
	TurnSec, WorkerTurnSec            float64
	StartupSec, CatalogSec, DetachSec float64
	VerifySec, MaxContextRounds       int
	Gate                              *reviewpolicy.GateExecutionPolicy
}

type Timeouts struct {
	CallSec, HostSec, ShutdownGraceSec int
	ChildTermGraceSec, IOPollSec       float64
}

func DefaultTimeoutOptions() TimeoutOptions {
	model := modelpolicy.Default()
	gate := reviewpolicy.GetGateExecutionPolicy()
	return TimeoutOptions{
		TurnSec: model.MaxTurnSec(), WorkerTurnSec: model.MaxWorkerTurnSec(),
		StartupSec: runner.PoolStartupTimeoutSec, CatalogSec: model.Timeouts["model_catalog_sec"], DetachSec: model.Timeouts["detach_sec"],
		VerifySec: worktree.VerifyTimeoutSec, MaxContextRounds: model.WorkerContext.MaxContextRounds, Gate: &gate,
	}
}

func DefaultTimeouts() Timeouts {
	o := DefaultTimeoutOptions()
	return o.finish(o.serialBudget())
}

func (o TimeoutOptions) validDurations() bool {
	for _, seconds := range []float64{o.StartupSec, o.CatalogSec, o.DetachSec, o.TurnSec, o.WorkerTurnSec} {
		if seconds <= 0 || math.IsNaN(seconds) || math.IsInf(seconds, 0) {
			return false
		}
	}
	return o.VerifySec > 0 && o.MaxContextRounds >= 0
}

func DeriveTimeouts(options TimeoutOptions) (Timeouts, error) {
	if !options.validDurations() {
		return Timeouts{}, fmt.Errorf("Expected positive finite timeouts and whole verification seconds")
	}
	if options.Gate != nil {
		if err := reviewpolicy.ValidateGateExecutionPolicy(*options.Gate); err != nil {
			return Timeouts{}, err
		}
	}
	serial := options.serialBudget()
	if serial >= float64(math.MaxInt-bridgeHeadroomSec-hostHeadroomSec) {
		return Timeouts{}, fmt.Errorf("Timeout exceeds representable seconds")
	}
	return options.finish(serial), nil
}

func (o TimeoutOptions) serialBudget() float64 {
	overhead := o.StartupSec + o.CatalogSec + o.DetachSec
	verify := float64(o.VerifySec)
	gate := verify
	if o.Gate != nil {
		gate = float64(o.Gate.QueueTimeoutSec) + float64(o.Gate.WallTimeoutSec)
	}
	serial := o.TurnSec + overhead + max(verify, gate)
	if o.MaxContextRounds > 0 {
		serial = max(serial, (1+float64(o.MaxContextRounds))*(o.WorkerTurnSec+overhead)+verify)
	}
	return serial
}

func (o TimeoutOptions) finish(serial float64) Timeouts {
	call := int(math.Ceil(serial)) + bridgeHeadroomSec
	term := o.DetachSec + childTermHeadroomSec
	return Timeouts{CallSec: call, HostSec: call + hostHeadroomSec, ChildTermGraceSec: term, ShutdownGraceSec: int(math.Ceil(term)) + shutdownHeadroomSec, IOPollSec: ioPollSec}
}
