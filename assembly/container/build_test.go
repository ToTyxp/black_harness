package container

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"testing"
	"time"

	reviewengine "bbx-go/boxes/review_engine"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
)

type boundClient struct {
	runner.CodexRunnerPort
	got     *string
	stopped bool
	timeout float64
}

func (c *boundClient) RunTurn(req runner.TurnRequest, id *string) (runner.TurnResult, error) {
	c.got = id
	c.stopped = req.CancelCheck()
	return runner.TurnResult{OK: !c.stopped}, nil
}
func (c *boundClient) DrainUnderLaunchLock(swap func() error, sec float64) error {
	c.timeout = sec
	return swap()
}

type workerIdentity struct {
	worktree.WorktreeOccPort
	err error
}

func (w workerIdentity) WorkerRequestID(r runner.TurnRequest) (string, error) {
	return "request/" + r.Repo, w.err
}

type pathGuard struct{ guard.SecurityGuardPort }

func (pathGuard) WorkerSeatbeltDeniedPaths(config, home *string) (map[string]struct{}, error) {
	return map[string]struct{}{*config: {}, *home: {}}, nil
}

func TestBuildRuntimeContract(t *testing.T) {
	var ref struct {
		Cases []struct {
			Paths, Ports []string
			Binding      bool
		}
	}
	data, err := os.ReadFile("../../tests/fixtures/binding.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &ref); err != nil || len(ref.Cases) != 1 {
		t.Fatal(err)
	}
	paths := ref.Cases[0].Paths
	root := t.TempDir()
	cfg, log := filepath.Join(root, paths[0]), filepath.Join(root, paths[1])
	t.Setenv("HOME", root)
	t.Setenv("BBX_CONFIG_DIR", cfg)
	t.Setenv("BBX_LOG_DIR", log)
	rt, err := BuildRuntime(RuntimeOptions{})
	if err != nil || rt.ConfigDir != cfg || rt.LogDir != log {
		t.Fatal(err, rt)
	}
	var ports []string
	for _, pair := range []struct {
		key     string
		service any
	}{{"guard", rt.Guard}, {"ledger", rt.Ledger}, {"runner", rt.Runner}, {"occ", rt.OCC}, {"review", rt.Review}, {"relay", rt.Relay}} {
		if pair.service != nil {
			ports = append(ports, pair.key)
		}
	}
	var binding guard.BranchBindingLookup = rt.OCC
	if !slices.Equal(ports, ref.Cases[0].Ports) || (binding == rt.OCC) != ref.Cases[0].Binding {
		t.Fatal(ports)
	}
	if _, err := os.Stat(cfg); !os.IsNotExist(err) {
		t.Fatalf("constructor touched pool configuration: %v", err)
	}
	if approved, err := rt.ConfirmMerge(worktree.MergeConfirmation{}); approved || err == nil {
		t.Fatalf("unexpected approval %v", err)
	}
}

func TestInvocationBinding(t *testing.T) {
	root := t.TempDir()
	for _, dir := range []string{"boxes/conductor/prompts", "hooks"} {
		if err := os.MkdirAll(filepath.Join(root, dir), 0700); err != nil {
			t.Fatal(err)
		}
	}
	for _, name := range []string{"pre-commit", "commit-msg"} {
		if err := os.WriteFile(filepath.Join(root, "hooks", name), nil, 0500); err != nil {
			t.Fatal(err)
		}
	}
	client := new(boundClient)
	done := make(chan struct{})
	if cancelCheck(nil) != nil || cancelCheck(done)() {
		t.Fatal("inactive cancellation")
	}
	opts := RuntimeOptions{SnapshotRoot: root, ConfigDir: filepath.Join(root, "cfg"), LogDir: filepath.Join(root, "log"), ReviewBranch: "feat/topic", Done: done}
	rt, err := assemble(opts, nil, func(RuntimeOptions, guard.SecurityGuardPort) (runner.CodexRunnerPort, error) { return client, nil })
	if err != nil || rt.HooksDir != filepath.Join(root, "hooks") {
		t.Fatal(err, rt)
	}
	engine := rt.Review.(reviewengine.ReviewEngine)
	if engine.PromptsDir != filepath.Join(root, "boxes", "conductor", "prompts") {
		t.Fatal(engine.PromptsDir)
	}
	log := new(recorder)
	id, err := engine.RecordTurnEvent(log, "work", runner.TurnResult{OK: true}, time.Now())
	if err != nil || id == "" || log.wrote.Metrics["branch"] != opts.ReviewBranch {
		t.Fatal(id, err, log.wrote)
	}
	rt.OCC = workerIdentity{}
	result, err := rt.workerTurn(runner.TurnRequest{Repo: "work"})
	if err != nil || !result.OK || client.stopped {
		t.Fatal(result, err, client)
	}
	close(done)
	result, err = rt.workerTurn(runner.TurnRequest{Repo: "work"})
	if err != nil || result.OK || client.got == nil || *client.got != "request/work" || !client.stopped {
		t.Fatal(result, err, client)
	}
	result, err = rt.workerTurn(runner.TurnRequest{CancelCheck: func() bool { return false }})
	if err != nil || !result.OK {
		t.Fatal(result, err)
	}
	sentinel := errors.New("bad identity")
	rt.OCC = workerIdentity{err: sentinel}
	if _, err := rt.workerTurn(runner.TurnRequest{}); !errors.Is(err, sentinel) {
		t.Fatal(err)
	}
	denied, err := runnerOptions(opts.ConfigDir, root, pathGuard{}).SeatbeltDeniedPaths(&root)
	if _, ok := denied[opts.ConfigDir]; !ok || err != nil || len(denied) != 2 {
		t.Fatal(denied, err)
	}
	opts.HooksDir = filepath.Join(root, "pinned")
	paths, err := runtimePaths(opts, nil)
	if err != nil || paths.HooksDir != opts.HooksDir {
		t.Fatal(err, paths)
	}
}

func TestConstructionErrors(t *testing.T) {
	broken := errors.New("missing")
	if _, err := assemble(RuntimeOptions{}, func() (string, error) { return "", broken }, nil); !errors.Is(err, broken) {
		t.Fatal(err)
	}
	fail := func(RuntimeOptions, guard.SecurityGuardPort) (runner.CodexRunnerPort, error) { return nil, broken }
	if _, err := assemble(RuntimeOptions{SnapshotRoot: t.TempDir()}, nil, fail); !errors.Is(err, broken) {
		t.Fatal(err)
	}
	if err := drain(t.TempDir(), nil, 1, fail); !errors.Is(err, broken) {
		t.Fatal(err)
	}
}

func TestDrainUsesResolvedConfiguration(t *testing.T) {
	root := t.TempDir()
	cfg := filepath.Join(root, "real")
	if err := os.Mkdir(cfg, 0700); err != nil {
		t.Fatal(err)
	}
	alias := filepath.Join(root, "alias")
	if err := os.Symlink(cfg, alias); err != nil {
		t.Fatal(err)
	}
	c := new(boundClient)
	factory := func(o RuntimeOptions, p guard.SecurityGuardPort) (runner.CodexRunnerPort, error) {
		if o.ConfigDir != cfg {
			t.Fatal(o.ConfigDir)
		}
		return c, nil
	}
	stop := errors.New("blocked")
	if err := drain(alias, func() error { return stop }, 7, factory); !errors.Is(err, stop) || c.timeout != 7 {
		t.Fatal(err, c.timeout)
	}
	t.Setenv("HOME", root)
	t.Setenv("BBX_CACHE_DIR", filepath.Join(root, "cache"))
	t.Setenv("CODEX_HOME", filepath.Join(root, "unused"))
	t.Setenv("CODEX_BIN", filepath.Join(root, "absent"))
	calls := 0
	if err := DrainUnderLaunchLock(alias, func() error { calls++; return nil }, 7); err != nil || calls != 1 {
		t.Fatal(err, calls)
	}
}
