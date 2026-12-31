package securityguard

import (
	"encoding/json"
	"os"
	"slices"
	"strings"
	"testing"
)

func TestGuardGitFlagsContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_gitflags.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Command string
			Confirm bool
		}
	}
	if err = json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	for _, tc := range fixture.Cases {
		words := strings.Fields(tc.Command)
		if got := isDestructiveGit(words[1], words[2:]); got != tc.Confirm {
			t.Errorf("%q confirmation=%t, want %t", tc.Command, got, tc.Confirm)
		}
	}
}
func TestGitArgs(t *testing.T) {
	for _, tc := range []struct {
		sub  string
		args []string
		want [][2]string
	}{
		{"branch", []string{"--for", "--force", "--no-fo", "--format=x", "--sort", "key"}, [][2]string{{"--for", ""}, {"--force", ""}, {"--no-fo", ""}, {"--format", "x"}, {"--sort", "key"}}},
		{"commit", []string{"-vmtitle", "-Skey", "--mess", "text", "--no-message", "-m"}, [][2]string{{"-v", ""}, {"-m", "title"}, {"-S", ""}, {"--message", "text"}, {"--no-message", ""}, {"-m", ""}}},
		{"clean", []string{"--end-of-options", "--force", "-n"}, [][2]string{{"--end-of-options", ""}, {"", "--force"}, {"", "-n"}}},
		{"checkout", []string{"-bnext", "-", "--unknown=value"}, [][2]string{{"-b", "next"}, {"", "-"}, {"--unknown", "value"}}},
	} {
		if got := scanGitArgs(tc.sub, tc.args); !slices.Equal(got, tc.want) {
			t.Errorf("%v: %v, want %v", tc.args, got, tc.want)
		}
	}
	if isDestructiveGit("stash", []string{"--quiet"}) || !isDestructiveGit("worktree", []string{"-q", "remove"}) {
		t.Fatal("unexpected stash or worktree confirmation")
	}
	for word, want := range map[string]bool{"--": false, "-a": false, "--stat": false, "--out=file": true, "--exec-path": true, "--text": true} {
		if got := gitExternalOption([]string{word}); got != want {
			t.Errorf("external option %s: %v", word, got)
		}
	}
}
