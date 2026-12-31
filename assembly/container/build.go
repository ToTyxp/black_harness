package container

import (
	"os"
	"path/filepath"
	"time"

	"bbx-go/assembly/egress"
	"bbx-go/assembly/lead"
	"bbx-go/assembly/ledger"
	codexrunner "bbx-go/boxes/codex_runner"
	reviewengine "bbx-go/boxes/review_engine"
	securityguard "bbx-go/boxes/security_guard"
	occ "bbx-go/boxes/worktree_occ"
	"bbx-go/contracts/ports/guard"
	ledgerport "bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/runtimeenv"
)

// Each CLI invocation has its own cancellation signal. Pass just that
// capability to workers, including continuation reads and synchronous reviews.
type invocationRunner struct {
	runner.CodexRunnerPort
	cancelled runner.CancelCheck
}

func cancelCheck(done <-chan struct{}) runner.CancelCheck {
	if done == nil {
		return nil
	}
	return func() bool {
		select {
		case <-done:
			return true
		default:
			return false
		}
	}
}

func (r invocationRunner) RunTurn(request runner.TurnRequest, requestID *string) (runner.TurnResult, error) {
	if request.CancelCheck == nil {
		request.CancelCheck = r.cancelled
	}
	return r.CodexRunnerPort.RunTurn(request, requestID)
}

func (rt *RuntimeContainer) workerTurn(request runner.TurnRequest) (runner.TurnResult, error) {
	id, err := rt.OCC.WorkerRequestID(request)
	if err != nil {
		return runner.TurnResult{}, err
	}
	return rt.Runner.RunTurn(request, &id)
}

func runtimePaths(opts RuntimeOptions, exe func() (string, error)) (RuntimeOptions, error) {
	if opts.SnapshotRoot == "" {
		path, err := exe()
		if err != nil {
			return RuntimeOptions{}, err
		}
		opts.SnapshotRoot = filepath.Dir(filepath.Dir(path))
	}
	opts.SnapshotRoot = runtimeenv.ResolvePath(opts.SnapshotRoot)
	if opts.ConfigDir == "" {
		opts.ConfigDir = runtimeenv.ResolveConfigDir(nil)
	} else {
		opts.ConfigDir = runtimeenv.ResolvePath(runtimeenv.ExpandHostPath(opts.ConfigDir, nil, ""))
	}
	if opts.LogDir == "" {
		opts.LogDir = runtimeenv.ResolveLogDir(nil)
	} else {
		opts.LogDir = runtimeenv.ResolvePath(runtimeenv.ExpandHostPath(opts.LogDir, nil, ""))
	}
	if opts.HooksDir == "" {
		hooks := filepath.Join(opts.SnapshotRoot, "hooks")
		if isHookBundle(hooks) {
			opts.HooksDir = hooks
		}
	} else {
		opts.HooksDir = runtimeenv.ResolvePath(runtimeenv.ExpandHostPath(opts.HooksDir, nil, ""))
	}
	return opts, nil
}

func isHookBundle(dir string) bool {
	for _, name := range []string{"pre-commit", "commit-msg"} {
		info, err := os.Stat(filepath.Join(dir, name))
		if err != nil || !info.Mode().IsRegular() {
			return false
		}
	}
	return true
}

func promptPath(root string) string {
	src := filepath.Join(root, "boxes", "conductor", "prompts")
	if info, err := os.Stat(src); err == nil && info.IsDir() {
		return src
	}
	return filepath.Join(filepath.Dir(root), "bbx-conductor", "prompts")
}

func runtimeRunner(options RuntimeOptions, policy guard.SecurityGuardPort) (runner.CodexRunnerPort, error) {
	return codexrunner.New(runnerOptions(options.ConfigDir, options.SnapshotRoot, policy))
}

func runnerOptions(configDir, snapshotRoot string, policy guard.SecurityGuardPort) codexrunner.RunnerOptions {
	return codexrunner.RunnerOptions{
		ConfigDir: configDir, SnapshotRoot: snapshotRoot,
		ApprovalHandler: policy.EvaluateRPCApproval,
		SandboxResolver: policy.ResolveTurnSandbox,
		SeatbeltDeniedPaths: func(home *string) (map[string]struct{}, error) {
			return policy.WorkerSeatbeltDeniedPaths(&configDir, home)
		},
	}
}

type runnerFactory func(RuntimeOptions, guard.SecurityGuardPort) (runner.CodexRunnerPort, error)

func BuildRuntime(options RuntimeOptions) (*RuntimeContainer, error) {
	return assemble(options, os.Executable, runtimeRunner)
}

func assemble(options RuntimeOptions, executable func() (string, error), create runnerFactory) (*RuntimeContainer, error) {
	opts, err := runtimePaths(options, executable)
	if err != nil {
		return nil, err
	}
	policy := securityguard.New()
	client, err := create(opts, policy)
	if err != nil {
		return nil, err
	}
	rt := &RuntimeContainer{
		RuntimeOptions: opts, Guard: policy, Runner: invocationRunner{client, cancelCheck(opts.Done)},
		Ledger: ledger.New(opts.LogDir), Relay: lead.NewWithDone(opts.ConfigDir, opts.Done), ConfirmMerge: opts.Dialog.ConfirmMerge,
	}
	events := NewWorkerEvents(rt.Ledger)
	rt.OCC = occ.NewWorktreeOccEngine(rt.workerTurn, occ.EngineOptions{
		ConfigDir: opts.ConfigDir, HooksDir: opts.HooksDir, WorkerEvents: &events,
		Fence: policy.CheckGitFence, ValidateVerifyCommand: policy.ValidateVerifyCommand,
		ActiveCOWPaths: client.ActiveCOWPaths, WriteUserOutput: egress.WriteOutputFile,
	})
	branch := opts.ReviewBranch
	rt.Review = reviewengine.ReviewEngine{
		OCC: rt.OCC, Guard: policy, Runner: rt.Runner, Ledger: rt.Ledger, PromptsDir: promptPath(opts.SnapshotRoot),
		RecordTurnEvent: func(log ledgerport.FactLedgerPort, repo string, turn runner.TurnResult, start time.Time) (string, error) {
			return RecordCodexTurnEvent(log, repo, turn, start, nil, branch), nil
		},
	}
	return rt, nil
}

// DrainUnderLaunchLock is called while publication owns the OCC writer lock.
func DrainUnderLaunchLock(configDir string, swap func() error, timeoutSec int) error {
	return drain(configDir, swap, timeoutSec, runtimeRunner)
}
func drain(configDir string, swap func() error, timeoutSec int, create runnerFactory) error {
	cfg := runtimeenv.ResolvePath(runtimeenv.ExpandHostPath(configDir, nil, ""))
	client, err := create(RuntimeOptions{ConfigDir: cfg}, securityguard.New())
	if err != nil {
		return err
	}
	return client.DrainUnderLaunchLock(swap, float64(timeoutSec))
}
