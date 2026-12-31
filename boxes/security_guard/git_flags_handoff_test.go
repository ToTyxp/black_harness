package securityguard

import (
	"testing"

	"bbx-go/contracts/policies/guardpolicy"
)

func TestGuardGitFlagsHandoff(t *testing.T) {
	for _, sub := range guardpolicy.GetGuardPolicy().HostConfirmation.GitForceAskSubcommands {
		if !isDestructiveGit(sub, nil) {
			t.Errorf("lost mandatory confirmation for %q", sub)
		}
	}
	for _, test := range []struct {
		args []string
		want bool
	}{
		{[]string{"-C", "sandbox", "commit", "--amend"}, true},
		{[]string{"-c", "--amend", "commit", "-m", "ordinary"}, false},
	} {
		sub, tail, _ := GitInvocation(test.args)
		if got := isDestructiveGit(sub, tail); got != test.want {
			t.Errorf("git %v, confirmation %t", test.args, got)
		}
	}
}
