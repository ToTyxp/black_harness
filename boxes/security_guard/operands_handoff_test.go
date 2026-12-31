package securityguard

import "testing"

func TestGuardOperandsHandoff(t *testing.T) {
	paths := ProtectedPaths{Home: "/home", ProtectSliceWorktrees: true}
	for _, test := range []struct{ source, cwd, want string }{
		{"touch file", "/r/.bbx-worktrees-r/wt-a", SliceWorktreeWriteDeny},
		{"touch .bbx-worktrees-r/wt-a", "/r", SliceWorktreeWriteDeny},
		{"git --git-dir=.git status", "/r", ""},
	} {
		segment := SplitCommands(test.source, paths.Home)[0]
		words, _ := VisibleExecution(segment)
		cmd, err := ParseSegment(segment, words, test.cwd, paths)
		if err != nil {
			t.Fatal(err)
		}
		if reason, err := operandDenial(cmd, test.cwd, test.cwd, paths, "", false, true, true, false, DefaultBranchWriteScope(), false); err != nil || reason != test.want {
			t.Errorf("%q => %q %v", test.source, reason, err)
		}
	}
	segment := SplitCommands("cat ./bad\x00", "/home")[0]
	words, _ := VisibleExecution(segment)
	bad, err := ParseSegment(segment, words, "/r", paths)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := operandDenial(bad, "/r", "/r", paths, "", false, false, false, false, BranchWriteScope{}, false); err == nil {
		t.Fatal("operand error lost")
	}
}
