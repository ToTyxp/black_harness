package suite

import (
	"io"
	"os/exec"
	"path/filepath"
	"slices"

	"bbx-go/internal/check/report"
)

// Race is the sole CGO-enabled test process. Its events never supply coverage.
func Race(root string, env []string, dir string, out io.Writer) error {
	return run(raceCommand(root, env), filepath.Join(dir, "race.jsonl"), out, report.RaceSummary)
}

func raceCommand(root string, env []string) *exec.Cmd {
	// os/exec uses the last value. Clip prevents appending into the caller's array.
	return command(root, append(slices.Clip(env), "CGO_ENABLED=1"), "-race", "./...")
}
