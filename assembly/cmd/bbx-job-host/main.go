// Command bbx-job-host executes a registered batch after PID handoff.
package main

import (
	"io"
	"os"

	"bbx-go/assembly/container"
	"bbx-go/assembly/jobhost"
)

var buildRuntime = container.BuildRuntime

func runtimeForCamp() (jobhost.Runtime, error) {
	rt, err := buildRuntime(container.RuntimeOptions{})
	if err != nil {
		return jobhost.Runtime{}, err
	}
	return jobhost.Runtime{OCC: rt.OCC, ConfigDir: rt.ConfigDir, LogDir: rt.LogDir, SnapshotRoot: rt.SnapshotRoot, OpenWriter: container.OpenOCCWriter}, nil
}

func launch(args []string, in *os.File, diag io.Writer, exit func(int)) {
	if code := jobhost.Main(args, in, diag, runtimeForCamp); code != 0 {
		exit(code)
	}
}

func main() { launch(os.Args[1:], os.Stdin, os.Stderr, os.Exit) }
