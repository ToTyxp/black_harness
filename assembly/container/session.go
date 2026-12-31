package container

import (
	"os"
	"path/filepath"
	"regexp"
	"strings"

	"bbx-go/contracts/primitives/runtimeenv"
)

var agySessionID = regexp.MustCompile("^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

func IsAGYSessionID(raw string) bool { return agySessionID.MatchString(raw) }

func AGYBrainDir() string {
	return filepath.Join(runtimeenv.ResolveHostHome(nil), ".gemini", "antigravity", "brain")
}

// FindAGYSession accepts an ID or an immediate child of the configured brain.
// Check parent hops before Clean, which would silently discard them.
func FindAGYSession(raw string) string {
	brain := AGYBrainDir()
	if IsAGYSessionID(raw) {
		raw = filepath.Join(brain, raw)
	}
	if !filepath.IsAbs(raw) || strings.Contains(raw, "/../") || strings.HasSuffix(raw, "/..") {
		return ""
	}
	path := filepath.Clean(raw)
	if !IsAGYSessionID(filepath.Base(path)) {
		return ""
	}
	root, err := filepath.EvalSymlinks(brain)
	if err != nil || (filepath.Dir(path) != brain && filepath.Dir(path) != root) {
		return ""
	}
	info, err := os.Lstat(path)
	if err != nil || !info.IsDir() {
		return ""
	}
	return path
}
