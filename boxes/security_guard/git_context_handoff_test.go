package securityguard

import "testing"

func TestGitContextHandoff(t *testing.T) {
	p := ProtectedPaths{Home: "/home"}
	for _, tc := range []struct {
		source                  string
		export, mutates, opaque bool
	}{
		{"GIT_ONE=val echo hi", false, true, false},
		{"export GIT_ONE=val", true, true, false},
		{"unset GIT_ONE", false, true, false},
		{"git status", false, false, false},
		{"git -C dir checkout branch", false, true, false},
		{"git $SUB", false, true, false},
		{"eval arg", false, true, true},
		{"sh -c pwd", false, false, true},
		{"A=1", false, false, false},
	} {
		segment := SplitCommands(tc.source, p.Home)[0]
		mutates, opaque, err := mutatesGitHeadOrEnv(segment, "/repo", p, tc.export)
		if err != nil || mutates != tc.mutates || opaque != tc.opaque {
			t.Errorf("%s got (%v,%v), %v", tc.source, mutates, opaque, err)
		}
	}
	if _, _, err := mutatesGitHeadOrEnv(ShellCommand{Words: []string{"/a\x00"}}, "/repo", p, false); err == nil {
		t.Fatal("invalid path accepted")
	}
}
