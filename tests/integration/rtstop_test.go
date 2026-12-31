package integration

import (
	"testing"

	"bbx-go/assembly/container"
	"bbx-go/contracts/ports/runner"
)

type offlineRunner struct {
	runner.CodexRunnerPort
	fenced []runner.AttemptIdentity
}

func (p *offlineRunner) RecordedStop(runner.AttemptIdentity, *string, *string, *string) (runner.StopConfirmation, error) {
	return runner.StopConfirmation{}, nil
}
func (p *offlineRunner) ReadPoolLiveStatus() (runner.PoolLiveSnapshot, error) {
	return runner.NewPoolLiveSnapshot(false), nil
}
func (p *offlineRunner) FenceOfflineUnstarted(id runner.AttemptIdentity) (runner.StopConfirmation, error) {
	p.fenced = append(p.fenced, id)
	pool := "p"
	return runner.StopConfirmation{Confirmed: true, Reason: "not_started", PoolInstanceID: &pool, Unstarted: &id}, nil
}
func TestOfflineReservationAuthority(t *testing.T) {
	cfg := t.TempDir()
	port := &offlineRunner{}
	rt := container.RuntimeContainer{RuntimeOptions: container.RuntimeOptions{ConfigDir: cfg}, Runner: port}
	identity, err := runner.NewAttemptIdentity("r", "a", "l", 2)
	if err != nil {
		t.Fatal(err)
	}
	binding := map[string]any{"request_id": "r", "attempt_id": "a", "lease_id": "l", "generation": 2, "runner_authority": runner.RunnerAuthorityFor(t.TempDir()), "host_exited": true}
	proof, err := rt.ConfirmStopped(binding)
	if err != nil || proof.Confirmed || len(port.fenced) != 0 {
		t.Fatalf("foreign config could fence: %v %v", proof, err)
	}
	binding["runner_authority"] = runner.RunnerAuthorityFor(cfg)
	proof, err = rt.ConfirmStopped(binding)
	if err != nil || !proof.ProvesUnstarted(identity) || len(port.fenced) != 1 || port.fenced[0] != identity {
		t.Fatalf("lost attempt binding: %v %v", proof, err)
	}
}
