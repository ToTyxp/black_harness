// Command bbx-runtime-hook dispatches a single Antigravity host event.
package main

import (
	"io"
	"os"

	"bbx-go/assembly/container"
	"bbx-go/assembly/egress"
	"bbx-go/assembly/runtimehook"
)

func build() (runtimehook.Runtime, error) {
	return bind(container.BuildRuntime(container.RuntimeOptions{}))
}

func bind(rt *container.RuntimeContainer, err error) (runtimehook.Runtime, error) {
	if err != nil {
		return runtimehook.Runtime{}, err
	}
	return runtimehook.Runtime{Ledger: rt.Ledger, Guard: rt.Guard, BranchBinding: rt.OCC}, nil
}

func run(args []string, in io.Reader, out, diag io.Writer, exit func(int)) {
	if err := runtimehook.Run(args, in, out, build); err != nil {
		egress.EmitDiagStderr(diag, err.Error(), true)
		exit(1)
	}
}

func main() {
	run(os.Args[1:], os.Stdin, os.Stdout, os.Stderr, os.Exit)
}
