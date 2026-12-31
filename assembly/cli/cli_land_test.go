package cli_test

import (
	"encoding/json"
	"errors"
	"testing"

	"bbx-go/assembly/cli"
	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/worktree"
)

type landingPort struct {
	worktree.WorktreeOccPort
	body      map[string]any
	repo, run string
	handoff   bool
	err       error
}

func (p *landingPort) LandBatch(repo, run string, handoff bool) (map[string]any, error) {
	p.repo, p.run, p.handoff = repo, run, handoff
	return p.body, p.err
}

func TestCLILandBatchContract(t *testing.T) {
	for _, tc := range deliveryCases(t, "cli_land") {
		log := &deliveryLog{id: tc.EventID}
		port := &landingPort{}
		if err := json.Unmarshal(tc.Port, &port.body); err != nil {
			t.Fatal(err)
		}
		rt := &container.RuntimeContainer{Ledger: log, OCC: port}
		got, code, err := cli.HandleLandBatch(rt, grammar.Namespace{Command: tc.Command, Values: tc.Args})
		tc.check(t, log, got, code, err)
		if port.repo != tc.Args["repo"] || port.run != tc.Args["run_id"] || port.handoff != tc.Args["handoff"] {
			t.Fatal("wrong landing parameters")
		}
		if _, exists := port.body["preflight_event_id"]; exists {
			t.Fatal("wrote diagnostic ID to original landing")
		}
		port.err = errors.New("landing failed")
		if body, _, err := cli.HandleLandBatch(rt, grammar.Namespace{Values: tc.Args}); body != nil || !errors.Is(err, port.err) || log.calls != 1 {
			t.Fatal("misreported failed landing")
		}
	}
}
