package runtimehook

import (
	"io"
	"os"
	"path/filepath"
	"regexp"
	"syscall"
	"unicode/utf8"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/receipt"
)

var outputEnd = regexp.MustCompile("^\\.?(?:$|[\\s\\x0b\\x1c-\\x1f\\x{85}\\p{Z}'\"`),])")

func outputStep(raw, root string) string {
	prefix := regexp.QuoteMeta(filepath.Join(root, ".system_generated", "steps"))
	pattern := regexp.MustCompile("(?:^|[\\s\\x0b\\x1c-\\x1f\\x{85}\\p{Z}'\"`(])" + prefix + "/([0-9]+)/output\\.txt")
	step := ""
	for _, match := range pattern.FindAllStringSubmatchIndex(raw, -1) {
		if !outputEnd.MatchString(raw[match[1]:]) {
			continue
		}
		if step != "" {
			return ""
		}
		step = raw[match[2]:match[3]]
	}
	return step
}

func overflowReceipt(raw, dir, session string) (map[string]any, *int) {
	if !container.IsAGYSessionID(session) || !filepath.IsAbs(dir) || filepath.Base(dir) != session || container.FindAGYSession(dir) != filepath.Clean(dir) {
		return nil, nil
	}
	step := outputStep(raw, dir)
	if step == "" {
		return nil, nil
	}
	return readStep(dir, step)
}

// Pin each directory before opening its child. Root.OpenRoot permits local
// symlinks, so verify each opened handle against its non-following directory entry.
func readStep(dir, step string) (map[string]any, *int) {
	root, err := os.OpenRoot(dir)
	if err != nil {
		return nil, nil
	}
	defer root.Close()
	top, err := os.Lstat(dir)
	if err != nil || !sameDirectory(root, top) {
		return nil, nil
	}
	for _, part := range []string{".system_generated", "steps", step} {
		child, err := root.OpenRoot(part)
		if err != nil {
			return nil, nil
		}
		defer child.Close()
		entry, err := root.Lstat(part)
		if err != nil || !sameDirectory(child, entry) {
			return nil, nil
		}
		root = child
	}
	file, err := root.OpenFile("output.txt", os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, nil
	}
	defer file.Close()
	entry, err := root.Lstat("output.txt")
	if err != nil || !entry.Mode().IsRegular() {
		return nil, nil
	}
	return readOverflow(file, entry)
}

func sameDirectory(dir *os.Root, entry os.FileInfo) bool {
	info, err := dir.Stat(".")
	return err == nil && os.SameFile(info, entry)
}

func readOverflow(file *os.File, entry os.FileInfo) (map[string]any, *int) {
	info, err := file.Stat()
	if err != nil || !os.SameFile(info, entry) || info.Size() > receipt.MCPOutputLimitBytes {
		return nil, nil
	}
	data, err := io.ReadAll(io.LimitReader(file, receipt.MCPOutputLimitBytes+1))
	if err != nil || int64(len(data)) != info.Size() || !utf8.Valid(data) {
		return nil, nil
	}
	return DecodeBBXResultJSON(string(data))
}
