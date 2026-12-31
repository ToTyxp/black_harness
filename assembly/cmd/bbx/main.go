// Command bbx runs one command against an invocation-local set of BBX ports.
package main

import (
	"context"
	"io"
	"os"
	"os/signal"
	"syscall"

	"bbx-go/assembly/cli"
	"bbx-go/assembly/confirmation"
	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
)

func main() { launch(os.Args, os.Stdin, os.Stdout, os.Exit) }

func runtimeFor(ctx context.Context, args grammar.Namespace) (*container.RuntimeContainer, error) {
	opts := container.RuntimeOptions{Done: ctx.Done()}
	switch args.Command {
	case "review":
		opts.ReviewBranch = cli.Text(args, "branch")
	case "merge-main":
		opts.Dialog = confirmation.Native
	}
	return container.BuildRuntime(opts)
}

func launch(argv []string, in io.Reader, out io.Writer, exit func(int)) {
	pipe := make(chan os.Signal, 1)
	signal.Notify(pipe, syscall.SIGPIPE)
	code := cli.Run(context.Background(), argv, in, out, runtimeFor, cli.Dispatch)
	signal.Stop(pipe)
	if code != 0 {
		exit(code)
	}
}
