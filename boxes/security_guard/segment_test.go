package securityguard_test

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"testing"

	guard "bbx-go/boxes/security_guard"
)

func TestGuardSegmentContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_segment.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Home, CWD string
		Cases     []struct {
			Source, Program, Git          string
			Words, Args, Script, Operands []string
			BBX, Literal, Nested          bool
			CWD                           string   `json:"command_cwd"`
			GitArgs                       []string `json:"git_args"`
			GitOptions                    []string `json:"git_options"`
			ShellArgv                     []string `json:"shell_argv"`
			Subcommand                    string   `json:"bbx_subcommand"`
		}
	}
	if err = json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	paths := guard.ProtectedPaths{Home: f.Home}
	for _, tc := range f.Cases {
		segment := guard.SplitCommands(tc.Source, f.Home)[0]
		words, dirs := guard.VisibleExecution(segment)
		cwd := f.CWD
		if len(dirs) > 0 {
			cwd = dirs[len(dirs)-1]
		}
		p, err := guard.ParseSegment(segment, words, cwd, paths)
		if err != nil || p.Program != tc.Program || p.CommandCWD != tc.CWD || p.GitSubcommand != tc.Git || p.BBX != tc.BBX || p.BBXSubcommand() != tc.Subcommand || p.NestedShell() != tc.Nested || p.LiteralPathspecs() != tc.Literal ||
			!slices.Equal(p.Words, tc.Words) || !slices.Equal(p.Args, tc.Args) || !slices.Equal(p.Script, tc.Script) || !slices.Equal(p.ShellArgv, tc.ShellArgv) || !slices.Equal(p.GitOptions, tc.GitOptions) || !slices.Equal(p.GitArgs, tc.GitArgs) {
			t.Errorf("segment %q: %+v, %v", tc.Source, p, err)
		}
		got, err := p.OperandPaths(f.CWD, "/example/git", paths)
		slices.Sort(got)
		if err != nil || !slices.Equal(got, tc.Operands) {
			t.Errorf("%q paths %q want %q, err %v", tc.Source, got, tc.Operands, err)
		}
	}
}

func TestGuardSegmentHandoff(t *testing.T) {
	t.Setenv("BBX_TEST_GUARD_PATH", "/example/fixture")
	values, err := guard.PathCandidates("--file=$BBX_TEST_GUARD_PATH", "/repo", "/home")
	if err != nil || !slices.Contains(values, "/example/fixture") || !slices.Contains(values, "/repo/$BBX_TEST_GUARD_PATH") {
		t.Fatal(values, err)
	}
	home := t.TempDir()
	if err := os.Symlink("bbx", filepath.Join(home, "alias")); err != nil {
		t.Fatal(err)
	}
	paths := guard.ProtectedPaths{Home: home}
	parse := func(raw string) (guard.ParsedSegment, error) {
		segment := guard.SplitCommands(raw, home)[0]
		words, _ := guard.VisibleExecution(segment)
		return guard.ParseSegment(segment, words, home, paths)
	}
	p, err := parse("./alias status")
	if err != nil || !p.BBX || p.BBXSubcommand() != "status" {
		t.Fatalf("resolved command %+v, %v", p, err)
	}
	p, err = parse("git -c core.hooksPath=/dev/null status")
	if err != nil {
		t.Fatal(err)
	}
	got, err := p.OperandPaths(home, home, paths)
	if err != nil || !slices.Equal(got, []string{home + "/git", home + "/-c", home + "/status"}) {
		t.Fatal(got, err)
	}
	for _, s := range []string{"/bad\x00 argument", "sh ./bad\x00"} {
		if _, err := parse(s); err == nil {
			t.Errorf("invalid program accepted: %q", s)
		}
	}
	values, err = guard.PathCandidates("file:///bad%XX%20name?", "/example", "/h")
	if err != nil || !slices.Equal(values, []string{"/bad%XX name", "/example/file:///bad%XX%20name?"}) {
		t.Fatal(values, err)
	}
	for _, s := range []string{"echo ./bad\x00", "echo file://[invalid"} {
		p, err := parse(s)
		if err != nil {
			t.Fatal(err)
		}
		if got, err := p.OperandPaths(home, home, paths); err == nil || got != nil {
			t.Errorf("invalid path accepted: %q", s)
		}
	}
	values, err = guard.PathCandidates("$BBX_NO_SUCH_VAR_613", home, home)
	if err != nil || !slices.Contains(values, home+"/$BBX_NO_SUCH_VAR_613") {
		t.Fatal(values, err)
	}
}
