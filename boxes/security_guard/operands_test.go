package securityguard

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func TestGuardOperandsContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_operands.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct{ Command, Reason string }
	}
	if err = json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	p := ProtectedPaths{Home: "/home", Roots: flagSet("/secret"), ProtectSliceWorktrees: true, Host: true}
	for _, tc := range fixture.Cases {
		seg := SplitCommands(tc.Command, p.Home)[0]
		words, _ := VisibleExecution(seg)
		cmd, err := ParseSegment(seg, words, "/repo", p)
		if err != nil {
			t.Fatal(err)
		}
		writes := cmd.Program != "cat"
		reason, err := operandDenial(cmd, "/repo", "/repo", p, "", false, writes, writes, false, DefaultBranchWriteScope(), false)
		if err != nil || reason != tc.Reason {
			t.Errorf("%s: %q, %v, want %q", tc.Command, reason, err, tc.Reason)
		}
	}
}

func TestTransferOptions(t *testing.T) {
	for _, tc := range []struct {
		words             string
		target            string
		operands          []string
		recursive, direct bool
	}{
		{"-rtout a b", "out", []string{"a", "b"}, true, false},
		{"--target-directory out --suffix bak -v a", "out", []string{"a"}, false, false},
		{"--target-directory=dir --archive -- -x", "dir", []string{"-x"}, true, false},
		{"--no-target-directory -S .b a b", "", []string{"a", "b"}, false, true},
		{"-Tr a b", "", []string{"a", "b"}, true, true},
		{"-t", "", nil, false, false},
	} {
		got := transferOperands(strings.Fields(tc.words))
		if got.targetDir != tc.target || got.recursive != tc.recursive || got.direct != tc.direct || !slices.Equal(got.operands, tc.operands) {
			t.Errorf("%s => %+v", tc.words, got)
		}
	}
	for _, tc := range []struct {
		cmd   string
		paths []string
	}{
		{"find -L -- -O2 -Dopt -D search -f one two -delete", []string{"one", "two"}},
		{"find -delete", []string{"."}}, {"rm -rf -- -option", []string{"-option"}},
		{"chmod -R -rx a b", []string{"a", "b"}}, {"chown --recursive --reference other file", []string{"file"}},
		{"chgrp team data", nil}, {"chmod -R u+w dir", []string{"dir"}},
	} {
		words := strings.Fields(tc.cmd)
		if got := directoryMutationOperands(words[0], words[1:]); !slices.Equal(got, tc.paths) {
			t.Errorf("%s => %v", tc.cmd, got)
		}
	}
	if !slices.Equal(findDeletionRoots([]string{"-f"}), []string{"."}) || !followsFindLinks("-L") || followsFindLinks("-P") {
		t.Fatal("find roots")
	}
}

func TestRecursiveSources(t *testing.T) {
	base := t.TempDir()
	p := ProtectedPaths{}
	for _, name := range []string{"data-a", "data-b", "literal{a,b}", "-unsafe"} {
		if err := os.WriteFile(filepath.Join(base, name), nil, 0600); err != nil {
			t.Fatal(err)
		}
	}
	for _, word := range []string{"data-*", "data-{a,b}"} {
		got, err := recursiveSources(word, base, p)
		if err != nil || !slices.Equal(got, []string{base + "/data-a", base + "/data-b"}) {
			t.Fatal(got, err)
		}
	}
	for _, word := range []string{"bad\x00", "bad\x00{a,b}", "{-a,b}", "{a}", "{a,}", "literal{a,b}", "-uns*", "data-[ab]", "**", "none*"} {
		if _, err := recursiveSources(word, base, p); err == nil {
			t.Errorf("accepted %q", word)
		}
	}
}

func TestCopyDestinationChecks(t *testing.T) {
	base := t.TempDir()
	for _, dir := range []string{"src/child", "dest"} {
		if err := os.MkdirAll(filepath.Join(base, dir), 0700); err != nil {
			t.Fatal(err)
		}
	}
	p := ProtectedPaths{ProtectSliceWorktrees: true}
	probe := func(args ...string) (string, error) {
		return copyTargetDenial(ParsedSegment{CommandCWD: base, Args: args}, p, "", false)
	}
	for _, args := range [][]string{{"src"}, {"-r", "src", "dest"}, {"--target-dir=dest", "src"}} {
		if reason, err := probe(args...); err != nil || reason != "" {
			t.Fatal(reason, err)
		}
	}
	if err := os.Symlink("loop", base+"/loop"); err != nil {
		t.Fatal(err)
	}
	for _, args := range [][]string{{"src", strings.Repeat("x", 300)}, {"src", "nul\x00"}, {"-r", "src", "loop"}, {"nul\x00", "dest"}, {"-r", "missing", "dest"}} {
		if _, err := probe(args...); err == nil {
			t.Errorf("accepted %v", args)
		}
	}
	if err := os.MkdirAll(base+"/src/.bbx-worktrees-demo", 0700); err != nil {
		t.Fatal(err)
	}
	if got, err := probe("-r", "src", "dest"); err != nil || got != SliceWorktreeWriteDeny {
		t.Fatal(got, err)
	}
	if got, err := probe(".bbx-worktrees-demo", "dest"); err != nil || got != SliceWorktreeWriteDeny {
		t.Fatal(got, err)
	}
	if err := os.Symlink("nowhere", base+"/src/link"); err != nil {
		t.Fatal(err)
	}
	if _, err := probe("-r", "src", "dest"); err == nil {
		t.Fatal("unchecked link")
	}
}

func TestDirectoryMutations(t *testing.T) {
	base := t.TempDir()
	if err := os.Mkdir(base+"/folder", 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(base+"/folder/.git", nil, 0600); err != nil {
		t.Fatal(err)
	}
	cmd := ParsedSegment{Program: "rm", Args: []string{"-r", "folder"}, CommandCWD: base}
	for child, want := range map[bool]string{true: branchGlobDeny, false: directoryMetadataDeny} {
		reason, err := directoryMutationDenial(cmd, ProtectedPaths{}, "", false, child, BranchWriteScope{}, false)
		if err != nil || reason != want {
			t.Fatal(reason, err)
		}
	}
	if err := os.Symlink("loop", base+"/loop"); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		program string
		args    []string
	}{
		{"rm", []string{"-r", "a\x00"}}, {"mv", []string{"x", "a\x00"}}, {"mv", []string{"x", "loop"}}, {"mv", []string{"a\x00", "dest"}}, {"rm", []string{"-r", "loop/sub"}},
	} {
		cmd.Program, cmd.Args = tc.program, tc.args
		if _, err := directoryMutationDenial(cmd, ProtectedPaths{}, "", false, false, BranchWriteScope{}, true); err == nil {
			t.Errorf("accepted %+v", tc)
		}
	}
	cmd.Program, cmd.Args = "mv", nil
	if got, err := directoryMutations(cmd, ""); err != nil || len(got) != 0 {
		t.Fatal(got, err)
	}
}
