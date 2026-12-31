package securityguard_test

import (
	"slices"
	"testing"

	guard "bbx-go/boxes/security_guard"
	port "bbx-go/contracts/ports/guard"
)

// The host inspects this text as data. No shell or other process is launched.
func TestGuardShellHandoff(t *testing.T) {
	source := "env -C sub cat <<'DATA' && echo ok\ntext & more\nDATA\ncommand -- git status"
	req := port.NewHostToolRequest("run_command")
	req.Args["CommandLine"] = source
	segments := guard.SplitCommands(req.Args["CommandLine"].(string), "/home")
	if len(segments) != 3 || !segments[0].HeredocQuoted || !segments[0].Literal || segments[0].Separator != "&&" || !slices.Equal(segments[1].Words, []string{"echo", "ok"}) {
		t.Fatalf("heredoc or control flow changed: %+v", segments)
	}
	program, dirs := guard.VisibleExecution(segments[0])
	if !slices.Equal(program, []string{"cat"}) || !slices.Equal(dirs, []string{"sub"}) {
		t.Fatalf("wrong wrapper handoff %q %q", program, dirs)
	}
	program, dirs = guard.VisibleExecution(segments[2])
	if !slices.Equal(program, []string{"git", "status"}) || len(dirs) != 0 {
		t.Fatalf("state leaked after heredoc: %q %q", program, dirs)
	}
	for _, raw := range []string{"cat <<DATA\ntext\nDATA", "cat <<'DATA'\ntext", "echo \"unclosed", "echo >"} {
		if first := guard.SplitCommands(raw, "/home")[0]; first.SyntaxOK || first.Literal {
			t.Errorf("unverifiable text accepted as literal: %q", raw)
		}
	}
}
