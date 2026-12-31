package securityguard

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"testing"
)

func TestGuardChainContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_chain.json")
	if err != nil {
		t.Fatal(err)
	}
	var sample struct {
		Cases []struct {
			Src, Denied string
			Frozen      bool
		}
	}
	if err = json.Unmarshal(data, &sample); err != nil || len(sample.Cases) == 0 {
		t.Fatal(err)
	}
	for _, tc := range sample.Cases {
		cmds := SplitCommands(tc.Src, "/home")
		c := newShellChain(cmds, "/repo", ShellOptions{FrozenGate: tc.Frozen})
		reason := ""
		for i, cmd := range cmds {
			reason = c.advance(i, cmd, flagSet("/repo"))
			if reason != "" {
				break
			}
		}
		if reason == "" {
			reason = c.finish()
		}
		if reason != tc.Denied {
			t.Errorf("%q got %q want %q", tc.Src, reason, tc.Denied)
		}
	}
}

func TestGuardChainHandoff(t *testing.T) {
	commands := SplitCommands("cd sub && echo first; echo second > report", "/home")
	c := newShellChain(commands, "/a", ShellOptions{})
	if !c.chainedWrites || c.advance(0, commands[0], flagSet("/a/sub")) != "" {
		t.Fatal(c)
	}
	ordered, err := c.ordered(ProtectedPaths{})
	if err != nil || !slices.Equal(ordered, []string{"/a/sub"}) {
		t.Fatal(ordered, err)
	}
	const worktree = "/project/.bbx-worktrees-sample/wt-run"
	if c.advance(1, commands[1], flagSet(worktree)) != "" {
		t.Fatal(c)
	}
	paths := ProtectedPaths{ProtectSliceWorktrees: true}
	ordered, err = c.ordered(paths)
	if err != nil || !slices.Equal(ordered, []string{worktree, "/a", "/a/sub"}) {
		t.Fatal(ordered, err)
	}
	link := filepath.Join(t.TempDir(), "loop")
	if err := os.Symlink(link, link); err != nil {
		t.Fatal(err)
	}
	c.locations[link] = struct{}{}
	if _, err := c.ordered(paths); err == nil {
		t.Fatal("cyclic directory not rejected")
	}
	tooMany := flagSet()
	for i := 0; i <= ShellMaxWorkingDirectories; i++ {
		tooMany[strconv.Itoa(i)] = struct{}{}
	}
	if c.advance(2, commands[2], tooMany) != "Too many possible command working directories." {
		t.Fatal("directory budget was not applied")
	}
}

func TestGuardChainPrecedence(t *testing.T) {
	var result ShellCheck
	result.include(ShellCheck{Ask: []string{"a", "", "a"}})
	if !slices.Equal(result.Ask, []string{"a"}) {
		t.Fatal(result)
	}
	result.include(ShellCheck{Confirm: []string{"b"}})
	result.include(ShellCheck{Confirm: []string{"b", "c"}, Ask: []string{"a"}})
	if len(result.Ask) != 0 || !slices.Equal(result.Confirm, []string{"b", "c"}) {
		t.Fatal(result)
	}
	variants := SplitCommands("echo x || echo y; cd sub && echo z", "/home")
	if chain := newShellChain(variants, "/a", ShellOptions{}); chain.direct || !chain.directTail || chain.sequenceEnd != 1 {
		t.Fatal(chain)
	}
	if chain := newShellChain(variants, "/a", ShellOptions{Worker: true}); chain.direct || chain.directTail {
		t.Fatal(chain)
	}
}
