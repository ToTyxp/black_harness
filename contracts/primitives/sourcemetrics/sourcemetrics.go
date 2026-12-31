// Package sourcemetrics ranks non-blocking advisories for changed production sources.
package sourcemetrics

import (
	"cmp"
	"fmt"
	"maps"
	"os"
	"path"
	"path/filepath"
	"slices"
	"strings"
	"unicode/utf8"

	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/contracts/primitives/pysource"
)

// HotspotPaths returns the eligible paths in repository order, independent of existence.
func HotspotPaths(changedFiles []string) []string {
	paths := make(map[string]bool)
	for _, file := range changedFiles {
		if isProductionSource(file) {
			paths[path.Clean(file)] = true
		}
	}
	return slices.Sorted(maps.Keys(paths))
}

func isProductionSource(file string) bool {
	if path.IsAbs(file) {
		return false
	}
	// Check the original parts before cleaning to avoid accepting a parent hop.
	for part := range strings.SplitSeq(file, "/") {
		switch part {
		case "tests", "test", "__tests__", "node_modules", "vendor", "target", "dist", "build", "docs", ".agents", "..":
			return false
		}
	}
	name := path.Base(path.Clean(file))
	ext := path.Ext(name)
	switch ext {
	case ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".rs", ".go", ".mbt", ".sh":
		return ext != name && !strings.Contains(name, ".generated.") && !pathrules.IsMetadataPath(path.Clean(file))
	}
	return false
}

func readSource(root, rel string) (string, bool) {
	file := root
	for part := range strings.SplitSeq(rel, "/") {
		file = filepath.Join(file, part)
		info, err := os.Lstat(file)
		if err != nil || info.Mode()&os.ModeSymlink != 0 || (!info.IsDir() && !info.Mode().IsRegular()) {
			return "", false
		}
	}
	data, err := os.ReadFile(file)
	if err != nil || !utf8.Valid(data) {
		return "", false
	}
	// The original read_text uses universal newline conversion.
	return strings.NewReplacer("\r\n", "\n", "\r", "\n").Replace(string(data)), true
}

type metrics struct {
	lines, cc int
	function  string
}

func measure(rel, source string) metrics {
	m := metrics{lines: strings.Count(source, "\n")}
	if source != "" && !strings.HasSuffix(source, "\n") {
		m.lines++
	}
	if path.Ext(rel) == ".py" {
		m.cc, m.function = pysource.PeakFunctionCC(source)
	}
	return m
}

func (m metrics) exceeds(lines, cc int) bool {
	return m.lines > lines || m.cc > cc
}

func delta(current, old int) string {
	return fmt.Sprintf(" [%+d, was %d]", current-old, old)
}

func (m metrics) describe(rel, lineDelta, ccDelta string) string {
	unit := "lines"
	if m.lines == 1 {
		unit = "line"
	}
	detail := ""
	if m.function != "" {
		detail = fmt.Sprintf(", max CC=%d%s in %s", m.cc, ccDelta, m.function)
	}
	return fmt.Sprintf("%s (%d %s%s%s)", rel, m.lines, unit, lineDelta, detail)
}

// CollectHotspotAdvisories compares each available source against policy limits.
// A nil baseline reports all violations. An empty baseline treats every file as new.
func CollectHotspotAdvisories(root string, changedFiles []string, maxFileLines, maxFunctionCC, maxItems int, baseSources map[string]string) []string {
	type advisory struct {
		severity    int
		rel, detail string
	}
	var ranked []advisory
	for _, rel := range HotspotPaths(changedFiles) {
		source, ok := readSource(root, rel)
		if !ok {
			continue
		}
		m := measure(rel, source)
		if !m.exceeds(maxFileLines, maxFunctionCC) {
			continue
		}
		lineDelta, ccDelta := "", ""
		if baseSources != nil {
			if previous, ok := baseSources[rel]; ok {
				old := measure(rel, previous)
				if !m.exceeds(max(maxFileLines, old.lines), max(maxFunctionCC, old.cc)) {
					continue
				}
				lineDelta, ccDelta = delta(m.lines, old.lines), delta(m.cc, old.cc)
			} else {
				lineDelta = " [new]"
			}
		}
		severity := max(m.lines*maxFunctionCC, m.cc*maxFileLines)
		ranked = append(ranked, advisory{severity, rel, m.describe(rel, lineDelta, ccDelta)})
	}
	slices.SortFunc(ranked, func(a, b advisory) int {
		return cmp.Or(cmp.Compare(b.severity, a.severity), cmp.Compare(a.rel, b.rel))
	})
	if maxItems < 0 {
		maxItems = max(0, len(ranked)+maxItems)
	}
	result := make([]string, min(maxItems, len(ranked)))
	for i := range result {
		result[i] = ranked[i].detail
	}
	return result
}
