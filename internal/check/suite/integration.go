// Package suite runs checks whose results are independent of unit coverage.
package suite

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"

	"bbx-go/internal/check/report"
)

// Integration tests the public handoffs in a candidate tree.
func Integration(root string, env []string, dir string, out io.Writer) error {
	cmd := command(root, env, "./tests/integration")
	return run(cmd, filepath.Join(dir, "integration.jsonl"), out, report.Summary)
}

func command(root string, env []string, args ...string) *exec.Cmd {
	cmd := exec.Command("go", append([]string{"test", "-json", "-count=1"}, args...)...)
	cmd.Dir, cmd.Env = root, env
	return cmd
}

func run(cmd *exec.Cmd, path string, out io.Writer, summarize func([]byte, io.Writer) error) error {
	log, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return err
	}
	var events, diagnostic bytes.Buffer
	cmd.Stdout, cmd.Stderr = io.MultiWriter(log, &events), &diagnostic
	// Keep failed events for diagnosis, including skips with a zero Go exit code.
	runErr := cmd.Run()
	err = errors.Join(runErr, log.Close(), summarize(events.Bytes(), out))
	if err != nil {
		return fmt.Errorf("%s (%s): %w\n%s", cmd, path, err, diagnostic.String())
	}
	return nil
}
