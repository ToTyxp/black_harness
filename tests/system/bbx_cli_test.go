package system_test

import (
	"bytes"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"testing"
)

// The frozen assembly.bbx_cli.main calls use argv[0]="bbx" and an isolated
// ledger. Every input exits at help or validation, before business dispatch.
func TestBBXCLIProcess(t *testing.T) {
	var fixture struct {
		Baseline string
		Cases    []struct {
			Args           []string
			Stdout, Stderr string
			Exit           int
			Events         []object
		}
	}
	readBaseline(t, "bbx_cli", &fixture)
	if fixture.Baseline != originalBBX {
		t.Fatal("unexpected BBX baseline")
	}
	binary := filepath.Join(t.TempDir(), "bbx")
	compileBBX(t, binary, "./assembly/cmd/bbx")
	var help, rejected []string
	for _, tc := range fixture.Cases {
		if len(tc.Args) == 2 && tc.Args[1] == "--help" {
			help = append(help, tc.Args[0])
		} else if tc.Exit != 0 && len(tc.Args) > 0 {
			rejected = append(rejected, tc.Args[0])
		}
		t.Run(strings.Join(tc.Args, " "), func(t *testing.T) {
			dir := t.TempDir()
			child := exec.CommandContext(t.Context(), binary, tc.Args...)
			child.Env = isolatedProcess(dir)
			child.Dir = dir
			var out, diagnostic bytes.Buffer
			child.Stdout, child.Stderr = &out, &diagnostic
			err := child.Run()
			var exit *exec.ExitError
			if err != nil && !errors.As(err, &exit) {
				t.Fatal(err)
			}
			if child.ProcessState.ExitCode() != tc.Exit || diagnostic.String() != tc.Stderr {
				t.Fatalf("exit %d, stderr %q, stdout %q; expected %d, %q and %q", child.ProcessState.ExitCode(), diagnostic.String(), out.String(), tc.Exit, tc.Stderr, tc.Stdout)
			}
			links := eventLinks{}
			if tc.Exit == 0 {
				if out.String() != tc.Stdout {
					t.Fatalf("help mismatch\ngot %s\nwant %s", out.String(), tc.Stdout)
				}
			} else {
				compareReceipt(t, links, out.String(), tc.Stdout)
			}
			checkEvents(t, dir, links, tc.Events)
		})
	}
	for _, arg := range []string{"--help", "gc"} {
		t.Run("closed stdout "+arg, func(t *testing.T) {
			read, write, err := os.Pipe()
			if err != nil {
				t.Fatal(err)
			}
			defer write.Close()
			if err = read.Close(); err != nil {
				t.Fatal(err)
			}
			dir := t.TempDir()
			child := exec.CommandContext(t.Context(), binary, arg)
			child.Dir, child.Env, child.Stdout = dir, isolatedProcess(dir), write
			var exit *exec.ExitError
			if err = child.Run(); !errors.As(err, &exit) {
				t.Fatal("closed pipe unexpectedly succeeded", err)
			}
			status := exit.Sys().(syscall.WaitStatus)
			if status.ExitStatus() != 141 && status.Signal() != syscall.SIGPIPE {
				t.Fatalf("unexpected pipe exit: %v", err)
			}
		})
	}
	slices.Sort(help)
	if len(slices.Compact(help)) != 18 {
		t.Fatal("expected help for every command")
	}
	for _, command := range help {
		if !slices.Contains(rejected, command) {
			t.Fatalf("no invalid-input case for %s", command)
		}
	}
}
