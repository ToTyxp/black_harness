// Package coverage checks raw Go coverage blocks without rounding percentages.
package coverage

import (
	"fmt"
	"regexp"
	"strconv"
	"strings"
)

// Match from the right so a source path can contain spaces and colons.
var record = regexp.MustCompile(`^(.+):([1-9][0-9]*)\.([1-9][0-9]*),([1-9][0-9]*)\.([1-9][0-9]*) ([0-9]+) ([0-9]+)$`)

type span struct {
	file                                 string
	startLine, startCol, endLine, endCol uint64
}

func (s span) valid(stmts uint64) bool {
	if s.startLine != s.endLine {
		return s.startLine < s.endLine
	}
	// Go emits zero-length blocks for empty switch cases and function bodies.
	return s.startCol < s.endCol || (s.startCol == s.endCol && stmts == 0)
}

// Check requires a hit on every nonempty block and at least one such block
// per expected file. files uses the import-path names written by go test.
func Check(data []byte, files []string) error {
	mode, body, _ := strings.Cut(string(data), "\n")
	switch mode {
	case "mode: set", "mode: count", "mode: atomic":
	default:
		return fmt.Errorf("invalid Go coverage header %q", mode)
	}
	if len(files) == 0 {
		return fmt.Errorf("empty coverage inventory")
	}
	measured := make(map[string]bool, len(files))
	for _, file := range files {
		measured[file] = false
	}
	seen := make(map[span]bool)
	for i, line := range strings.Split(strings.TrimSuffix(body, "\n"), "\n") {
		fields := record.FindStringSubmatch(line)
		if fields == nil {
			return fmt.Errorf("invalid coverage record at line %d: %q", i+2, line)
		}
		file := fields[1]
		if _, ok := measured[file]; !ok {
			return fmt.Errorf("%s: unexpected file in coverage profile", file)
		}
		var numbers [6]uint64
		for j, field := range fields[2:] {
			n, err := strconv.ParseUint(field, 10, 64)
			if err != nil {
				return fmt.Errorf("%s: invalid coverage value: %w", file, err)
			}
			numbers[j] = n
		}
		pos := span{file, numbers[0], numbers[1], numbers[2], numbers[3]}
		stmts, hits := numbers[4], numbers[5]
		if !pos.valid(stmts) || seen[pos] || (mode == "mode: set" && hits > 1) {
			return fmt.Errorf("invalid or duplicate coverage block: %s", line)
		}
		seen[pos] = true
		if stmts > 0 {
			if hits == 0 {
				return fmt.Errorf("%s:%d.%d,%d.%d: %d uncovered statements", file, pos.startLine, pos.startCol, pos.endLine, pos.endCol, stmts)
			}
			measured[file] = true
		}
	}
	for _, file := range files {
		if !measured[file] {
			return fmt.Errorf("%s: no measurable coverage blocks", file)
		}
	}
	return nil
}
