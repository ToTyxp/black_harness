package securityguard

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"testing"

	"bbx-go/contracts/ports/guard"
)

func TestGuardPreflightContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_preflight.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		CWD   string
		Cases []struct {
			Command, Denied, Rule string
			Worker                bool
		}
	}
	if err := json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	paths := ProtectedPaths{Home: "/example/home", Roots: flagSet("/blocked")}
	for _, tc := range f.Cases {
		opts := ShellOptions{Worker: tc.Worker}
		if opts.Worker {
			opts.Boundary = f.CWD
		}
		_, got, err := commandPreflight(SplitCommands(tc.Command, paths.Home)[0], f.CWD, paths, opts)
		if err != nil || got.Denied != tc.Denied || got.Rule != tc.Rule {
			t.Errorf("%s: %+v %v want %+v", tc.Command, got, err, tc)
		}
	}
}

func TestGuardPreflightHandoff(t *testing.T) {
	paths := ProtectedPaths{Home: "/example/home", Roots: flagSet("/blocked")}
	for _, tc := range []struct{ cmd, confirm, ask string }{
		{"sudo true", "sudo", ""}, {"sh ./publish-release.sh", "publish-release.sh", ""},
		{"bbx-release", "bbx-release", ""}, {"env -- ./bin/bbx-release", "bbx-release", ""},
		{"./publish-plugin-release.sh", "publish-plugin-release.sh", ""},
		{"bbx-release-notes", "", ""}, {"echo bbx-release", "", ""},
		{"git push", "git push", ""}, {"git commit --amend", "git commit --amend", ""},
		{"git reset", "git reset", ""}, {"bbx merge-main .", "bbx merge-main", ""},
		{"bbx gc . --apply", "bbx gc --apply", ""}, {"bbx update-spec .", "", "bbx update-spec"},
		{"git status", "", ""}, {"cat docs", "", ""}, {"sh -c 'echo example'", "", ""},
	} {
		_, check, err := commandPreflight(SplitCommands(tc.cmd, paths.Home)[0], "/example", paths, ShellOptions{})
		if err != nil || check.Denied != "" || !slices.Equal(check.Confirm, addReasons(nil, tc.confirm)) || !slices.Equal(check.Ask, addReasons(nil, tc.ask)) {
			t.Errorf("%q: %+v %v", tc.cmd, check, err)
		}
	}
	for _, cmd := range []string{"env -C x\x00 pwd", "./x\x00 argument", "sh ./bad\x00/python3"} {
		if _, _, err := commandPreflight(SplitCommands(cmd, paths.Home)[0], "/example", paths, ShellOptions{}); err == nil {
			t.Errorf("accepted %q", cmd)
		}
	}
	if _, check, err := commandPreflight(SplitCommands("pwd", paths.Home)[0], "/blocked", paths, ShellOptions{}); err != nil || check.Rule != protectedPath {
		t.Fatal(check, err)
	}
	paths.Turn = &guard.TurnSandboxPolicy{CWD: "/example", Role: "exec", Sandbox: "readonly", GitDirAccess: "none"}
	for _, tc := range []struct{ cmd, reason string }{
		{"node script", "Command cannot be confined to the turn policy."},
		{"git status", "Git metadata is outside the turn sandbox."},
		{"touch temp", "Write outside the turn sandbox."},
	} {
		_, check, err := commandPreflight(SplitCommands(tc.cmd, paths.Home)[0], "/example", paths, ShellOptions{Worker: true})
		if err != nil || check.Denied != tc.reason {
			t.Errorf("%s %+v %v", tc.cmd, check, err)
		}
	}
}

func TestGuardGitAdminDiscovery(t *testing.T) {
	root := t.TempDir()
	paths := ProtectedPaths{Home: root}
	policy := &guard.TurnSandboxPolicy{CWD: root, GitDirAccess: "read"}
	admin := filepath.Join(root, ".git")
	nested := filepath.Join(root, "sub")
	if rpcGitAdminDenied(nested, paths, policy, false) {
		t.Fatal("implicit metadata discovery denied")
	}
	if err := os.WriteFile(admin, []byte("not an object directory"), 0600); err != nil {
		t.Fatal(err)
	}
	if !rpcGitAdminDenied(nested, paths, policy, false) {
		t.Fatal("file-backed metadata accepted")
	}
	if err := os.Remove(admin); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(admin, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(admin, "commondir"), []byte("."), 0600); err != nil {
		t.Fatal(err)
	}
	if !rpcGitAdminDenied(nested, paths, policy, false) {
		t.Fatal("shared metadata accepted")
	}
	paths.Roots = flagSet(admin)
	if !rpcGitAdminDenied(nested, paths, policy, false) {
		t.Fatal("denied root accepted")
	}
	if err := os.Symlink("../../other", filepath.Join(root, "alias")); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(nested, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("../alias", filepath.Join(nested, ".git")); err != nil {
		t.Fatal(err)
	}
	if !rpcGitAdminDenied(nested, paths, policy, false) {
		t.Fatal("out-of-checkout metadata accepted")
	}
}

func TestGuardCDLocations(t *testing.T) {
	paths := ProtectedPaths{Home: "/example/home", Roots: flagSet("/blocked"), ProtectSliceWorktrees: true}
	const wt = "/example/.bbx-worktrees-demo/wt-task"
	for _, tc := range []struct {
		src    string
		worker bool
		want   []string
		reason string
	}{
		{"cd", false, []string{paths.Home}, ""},
		{"cd -- sub/../docs", false, []string{"/example/docs"}, ""},
		{"cd sub/../docs", true, []string{"/example/sub/../docs"}, ""},
		{"cd /blocked", false, nil, "Command touches a protected path."},
		{"cd -", true, nil, "Working directory cannot be determined."},
		{"cd - " + wt, false, []string{"/example", wt}, ""},
	} {
		p := checkedSegment{ParsedSegment: parseTurnSegment(t, tc.src, "/example")}
		got, reason, err := cdLocations(p, "/example", paths, ShellOptions{Worker: tc.worker, Readonly: tc.worker})
		if err != nil || reason != tc.reason || !slices.Equal(got, tc.want) {
			t.Errorf("%q got %q %q %v", tc.src, got, reason, err)
		}
	}
	root := t.TempDir()
	if err := os.Symlink("loop", filepath.Join(root, "loop")); err != nil {
		t.Fatal(err)
	}
	for _, src := range []string{"cd bad\x00", "cd - bad\x00", "cd - loop"} {
		p := checkedSegment{ParsedSegment: parseTurnSegment(t, src, root)}
		if _, _, err := cdLocations(p, root, paths, ShellOptions{}); err == nil {
			t.Errorf("accepted %s", src)
		}
	}
}
