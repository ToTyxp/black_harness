// Command bbx-release publishes a pinned, immutable BBX release pair.
package main

import (
	"context"
	"io"
	"os"

	"bbx-go/assembly/container"
	"bbx-go/assembly/release"
)

func main() {
	run(os.Args[1:], os.Stdout, os.Stderr, os.Exit)
}

func run(args []string, stdout, stderr io.Writer, exit func(int)) {
	if status := release.Run(context.Background(), args, stdout, stderr, container.DrainUnderLaunchLock); status != 0 {
		exit(status)
	}
}
