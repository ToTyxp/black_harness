package integration

import (
	"context"
	"os"
	"os/exec"
	"strings"
	"testing"

	"bbx-go/assembly/cli"
	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

type cliTurnPeer struct {
	guard.SecurityGuardPort
	runner.CodexRunnerPort
	ledger.FactLedgerPort
	calls    []string
	observed runner.TurnRequest
	event    ledger.FactEventInput
}

func (p *cliTurnPeer) ValidateBBXPaths(phase string, values map[string]any, cwd string, child *string, archive bool) (*string, error) {
	p.calls = append(p.calls, phase)
	return nil, nil
}

func (p *cliTurnPeer) RunTurn(request runner.TurnRequest, id *string) (runner.TurnResult, error) {
	p.calls = append(p.calls, "turn")
	p.observed = request
	return runner.TurnResult{OK: true, RawText: "fixed response", Phase: "turn", Metrics: map[string]any{"step_count": 3}}, nil
}

func (p *cliTurnPeer) AppendEvent(event ledger.FactEventInput) (vocab.EventID, error) {
	p.calls = append(p.calls, "ledger")
	p.event = event
	return "event-id", nil
}

func TestCLITurnHandoff(t *testing.T) {
	repo := runtimeenv.ResolvePath(t.TempDir())
	for _, args := range [][]string{{"init", "-qb", "main"}, {"-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty", "-qm", "initial"}} {
		cmd := exec.Command("git", args...)
		cmd.Dir = repo
		cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL=" + os.DevNull, "HOME=" + repo, "TMPDIR=" + os.TempDir()}
		if data, err := cmd.CombinedOutput(); err != nil {
			t.Fatal(err, string(data))
		}
	}
	parsed, err := grammar.Parse([]string{"bbx", "exec", repo, "--prompt-text", "-", "--out", repo + "/answer"})
	if err != nil {
		t.Fatal(err)
	}
	args, err := grammar.DecodeNamespace(parsed)
	if err != nil {
		t.Fatal(err)
	}
	peer := new(cliTurnPeer)
	rt := &container.RuntimeContainer{Guard: peer, Runner: peer, Ledger: peer}
	cancel := false
	ctx := runner.WithTurnCancelCheck(context.Background(), func() bool { return cancel })
	payload, code, err := cli.HandleExec(ctx, rt, args, strings.NewReader("read the prompt"))
	if err != nil || code != 0 || payload["preflight_event_id"] != "event-id" || peer.event.Action != "turn_complete" || strings.Join(peer.calls, ",") != "exec,turn,ledger,exec" {
		t.Fatal(payload, code, err, peer.calls, peer.event)
	}
	if peer.observed.Prompt != "read the prompt" || peer.observed.CWD != repo || peer.observed.CancelCheck() {
		t.Fatal(peer.observed)
	}
	cancel = true
	if !peer.observed.CancelCheck() {
		t.Fatal("lost CLI cancellation capability")
	}
	if data, err := os.ReadFile(repo + "/answer"); err != nil || string(data) != "fixed response" {
		t.Fatal(err, string(data))
	}
}
