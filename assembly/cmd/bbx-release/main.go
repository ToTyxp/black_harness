// Command bbx-release publishes a pinned, immutable BBX release pair.
package main

import (
	"context"
	"io"
	"os"
	"os/signal"
	"syscall"

	"bbx-go/assembly/container"
	"bbx-go/assembly/release"
)

func main() {
	// Let stdout report EPIPE so a committed release can still be diagnosed.
	brokenPipe := make(chan os.Signal, 1)
	signal.Notify(brokenPipe, syscall.SIGPIPE)
	defer signal.Stop(brokenPipe)
	run(os.Args[1:], os.Stdout, os.Stderr, os.Exit)
}

func run(args []string, stdout, stderr io.Writer, exit func(int)) {
	if status := release.Run(context.Background(), args, stdout, stderr, container.DrainUnderLaunchLock); status != 0 {
		exit(status)
	}
}
