// Command bbx-codex-hook reads one project-scoped session or tool event.
package main

import (
	"bbx-go/assembly/codexhook"
	"bbx-go/assembly/confirmation"
	"bbx-go/assembly/container"
	"io"
	"os"
)

func build() (codexhook.Runtime, error) {
	return bind(container.BuildRuntime(container.RuntimeOptions{Dialog: confirmation.Native}))
}

func bind(rt *container.RuntimeContainer, err error) (codexhook.Runtime, error) {
	if err != nil {
		return codexhook.Runtime{}, err
	}
	return codexhook.Runtime{
		Guard: rt.Guard, Ledger: rt.Ledger, BranchBinding: rt.OCC,
		ConfigDir: rt.ConfigDir, Dialog: rt.Dialog,
	}, nil
}

func run(args []string, in io.Reader, out io.Writer, exit func(int)) {
	// An unresolved executable has an empty path and cannot pass the
	// active-release identity check.
	entry, _ := os.Executable()
	if err := codexhook.Run(args, in, out, entry, build); err != nil {
		exit(1)
	}
}

func main() { run(os.Args[1:], os.Stdin, os.Stdout, os.Exit) }
