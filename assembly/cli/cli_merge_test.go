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

type commandMergePort struct {
	worktree.WorktreeOccPort
	receipt                      worktree.MergeReceipt
	err                          error
	repo, branch, sha, collected string
	cleanup                      bool
}

func (p *commandMergePort) MergeMain(repo, branch, sha string, cleanup bool, confirm func(worktree.MergeConfirmation) (bool, error)) (worktree.MergeReceipt, error) {
	if ok, err := confirm(worktree.MergeConfirmation{Branch: branch}); err != nil || !ok {
		return worktree.MergeReceipt{}, errors.New("not confirmed")
	}
	p.repo, p.branch, p.sha, p.cleanup = repo, branch, sha, cleanup
	return p.receipt, p.err
}
func (p *commandMergePort) MergeBranch(repo, branch, sha string, cleanup bool) (worktree.MergeReceipt, error) {
	p.repo, p.branch, p.sha, p.cleanup = repo, branch, sha, cleanup
	return p.receipt, p.err
}
func (p *commandMergePort) GC(_ string, apply bool, ids []string) (map[string]any, error) {
	if apply && len(ids) == 1 {
		p.collected = ids[0]
	}
	return nil, nil
}

func TestCLIMergeContract(t *testing.T) {
	for _, tc := range deliveryCases(t, "cli_merge") {
		log := &deliveryLog{id: tc.EventID}
		port := &commandMergePort{}
		if err := json.Unmarshal(tc.Port, &port.receipt); err != nil {
			t.Fatal(err)
		}
		confirmed := false
		rt := &container.RuntimeContainer{OCC: port, Ledger: log, ConfirmMerge: func(c worktree.MergeConfirmation) (bool, error) {
			confirmed = true
			return c.Branch == tc.Args["branch"], nil
		}}
		handler := cli.HandleMergeBranch
		main := tc.Command == "merge-main"
		if main {
			handler = cli.HandleMergeMain
		}
		args := grammar.Namespace{Command: tc.Command, Values: tc.Args}
		data, code, err := handler(rt, args)
		tc.check(t, log, data, code, err)
		if confirmed != main || port.repo != tc.Args["repo"] || port.branch != tc.Args["branch"] || port.sha != tc.Args["verified_sha"] || port.cleanup != tc.Args["cleanup"] {
			t.Fatalf("wrong arguments for %s", tc.Command)
		}
		if (main && port.cleanup) != (port.collected == port.receipt.InstanceID) {
			t.Fatalf("wrong cleanup target %q", port.collected)
		}
		port.receipt.SliceDispositions["r"]["s"] = "coordinator_resolved"
		if data["slice_dispositions"].(map[string]map[string]string)["r"]["s"] != "engine_landed" {
			t.Fatal("receipt retained mutable disposition")
		}
		port.err = errors.New("merge failed")
		if data, _, err := handler(rt, args); !errors.Is(err, port.err) || data != nil || log.calls != 1 {
			t.Fatalf("misreported failed %s: %v %v", tc.Command, data, err)
		}
	}
}
