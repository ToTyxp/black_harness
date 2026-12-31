package suite

import (
	"io"
	"path/filepath"

	"bbx-go/internal/check/report"
)

// System tests the externally visible behavior of the built binary.
func System(root string, env []string, dir string, out io.Writer) error {
	cmd := command(root, env, "./tests/system")
	return run(cmd, filepath.Join(dir, "system.jsonl"), out, report.Summary)
}
