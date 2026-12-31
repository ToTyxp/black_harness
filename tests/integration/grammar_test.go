package integration

import (
	"testing"

	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/lead"
	"bbx-go/contracts/ports/worktree/snapshot"
)

func TestGrammarTracksPolicyAndPorts(t *testing.T) {
	for _, c := range []struct {
		cmd, flag     string
		args, choices []string
	}{
		{"lead", "--tier", []string{"--branch=feat/plan"}, lead.LeadTiers()},
		{"lead", "--action", []string{"--branch=feat/plan", "--tier=" + lead.LeadTiers()[0], "--conversation=id"}, lead.RelayResumeActions()},
		{"branch", "--coordinator", []string{"--branch=feat/plan", "--gate=test", "--goal=x"}, snapshot.BranchCoordinators()},
		{"run", "--effort", []string{"run", "slice"}, modelpolicy.Default().Roles["worker"].AllowedEfforts},
	} {
		base := append([]string{"bbx", c.cmd, "/repo"}, c.args...)
		for _, choice := range c.choices {
			argv := append(base, c.flag+"="+choice)
			if result, err := grammar.Parse(argv); err != nil || result.Values[c.flag[2:]] != choice {
				t.Fatalf("%v lost port choice: %+v (%v)", argv, result, err)
			}
		}
		if _, err := grammar.Parse(append(base, c.flag+"=outside-contract")); err == nil {
			t.Fatalf("%s accepted an unknown %s", c.cmd, c.flag)
		}
	}
}
