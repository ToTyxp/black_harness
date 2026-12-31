// Command bbx-pool-daemon owns the inherited broker lock through shutdown.
package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"sync"
	"syscall"

	"bbx-go/boxes/codex_runner/daemon"
	"bbx-go/boxes/codex_runner/diagnostics"
)

type daemonLog struct {
	sync.Mutex
	sink io.Writer
}

func (l *daemonLog) Write(p []byte) (int, error) {
	l.Lock()
	defer l.Unlock()
	return l.sink.Write(p)
}

func main() {
	execute(os.Args[1:], os.Stdin, os.Stderr, os.Exit)
}

func execute(args []string, in io.Reader, stderr *os.File, exit func(int)) {
	if err := launch(args, in, stderr); err != nil {
		fmt.Fprintln(stderr, err)
		exit(1)
	}
}

func launch(args []string, in io.Reader, stderr *os.File) (err error) {
	if len(args) != 4 {
		return errors.New("Expected config, codex, snapshot_root and lock_fd")
	}
	fd, err := strconv.Atoi(args[3])
	if err != nil || fd < 3 {
		return errors.New("Invalid pool lock descriptor")
	}
	defer func() { err = errors.Join(err, syscall.Close(fd)) }()
	config := args[0]
	diagnosticsLog := &daemonLog{sink: diagnostics.NewRollingLog(stderr, filepath.Join(config, diagnostics.DaemonLog))}
	previous := log.Writer()
	log.SetOutput(diagnosticsLog)
	defer log.SetOutput(previous)
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	return daemon.ServeUnix(ctx, config, args[1], args[2], in, diagnosticsLog)
}
