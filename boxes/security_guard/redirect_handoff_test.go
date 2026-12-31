package securityguard

import "testing"

func TestGuardRedirectHandoff(t *testing.T) {
	for _, tc := range []struct{ cmd, mode, reason string }{
		{"echo hi > file", "", "Read-only approvals cannot redirect output."},
		{"cat <<'END'\ntext\nEND\n", "", ""},
		{"cat <<'END'\ntext\nEND\n", "child_wt", "Branch locks require literal redirect paths."},
	} {
		segment := SplitCommands(tc.cmd, "/home")[0]
		reason, err := redirectDenial(segment, "/repo", ProtectedPaths{Home: "/home"}, "", true, true, tc.mode, BranchWriteScope{})
		if err != nil || reason != tc.reason {
			t.Errorf("%q: %q %v, want %q", tc.cmd, reason, err, tc.reason)
		}
	}
}
