package securityguard_test

import (
	"slices"
	"testing"

	securityguard "bbx-go/boxes/security_guard"
)

func TestGitScanHandoff(t *testing.T) {
	commands := securityguard.SplitCommands("git -C 'checkout folder' --no-pager status --short", "/home")
	if len(commands) != 1 {
		t.Fatal(commands)
	}
	words, _ := securityguard.VisibleExecution(commands[0])
	if len(words) == 0 || words[0] != "git" {
		t.Fatal(words)
	}
	sub, tail, globals := securityguard.GitInvocation(words[1:])
	overrides := securityguard.GitOverrides(globals)
	if sub != "status" || !slices.Equal(tail, []string{"--short"}) || len(overrides) != 1 || overrides[0].Directory() == nil || *overrides[0].Directory() != "checkout folder" {
		t.Fatal(sub, tail, overrides)
	}
}
