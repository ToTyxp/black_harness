package runtimeenv

import (
	"bytes"
	"crypto/sha256"
	"fmt"
	"os"
	"os/user"
	"path/filepath"
	"strings"
	"syscall"
	"unsafe"

	"bbx-go/vocab"
)

// Unlike filepath.Clean, Path.absolute retains ".." for symlink-aware callers.
func lexical(path string) string {
	var parts []string
	for _, part := range strings.Split(path, "/") {
		if part != "" && part != "." {
			parts = append(parts, part)
		}
	}
	out := strings.Join(parts, "/")
	if strings.HasPrefix(path, "/") {
		return "/" + out
	}
	if out == "" {
		return "."
	}
	return out
}

func absolute(path string) string {
	if !filepath.IsAbs(path) {
		cwd, _ := os.Getwd()
		path = cwd + "/" + path
	}
	return lexical(path)
}

func ResolveHostHome(env map[string]string) string {
	home := value(env, "HOME", "")
	if home == "" {
		home, _ = os.UserHomeDir()
	}
	return absolute(home)
}

// ExpandHostUser leaves shell operands intact, including redundant slashes.
func ExpandHostUser(raw, home string) string {
	return expandUser(raw, home, user.Lookup)
}

func expandUser(raw, home string, lookup func(string) (*user.User, error)) string {
	if !strings.HasPrefix(raw, "~") {
		return raw
	}
	name, _, _ := strings.Cut(raw[1:], "/")
	if name != "" {
		account, err := lookup(name)
		if err != nil {
			return raw
		}
		home = strings.TrimRight(account.HomeDir, "/")
		if home == "" && len(raw) == len(name)+1 {
			return "/"
		}
	}
	return home + raw[len(name)+1:]
}

func ExpandHostPath(raw string, env map[string]string, home string) string {
	if (raw == "~" || strings.HasPrefix(raw, "~/")) && home == "" {
		home = ResolveHostHome(env)
	}
	return lexical(ExpandHostUser(raw, home))
}

// Resolve links one component at a time so missing tails and dangling targets
// keep their lexical spelling. A loop is left unresolved, as in Path.resolve(strict=False).
func ResolvePath(path string) string {
	return follow("/", absolute(path), make(map[string]bool))
}

func follow(base, path string, active map[string]bool) string {
	if filepath.IsAbs(path) {
		base = "/"
	}
	for _, part := range strings.Split(path, "/") {
		name := filepath.Join(base, part)
		target, err := os.Readlink(name)
		if err == nil && !active[name] {
			active[name] = true
			base = follow(base, target, active)
			delete(active, name)
			continue
		}
		base = name
	}
	return base
}

// ResolveCanonicalPath also recovers the volume's spelling of the deepest
// existing directory on macOS. The rest need not exist.
func ResolveCanonicalPath(path string) string {
	resolved := ResolvePath(ExpandHostPath(path, nil, ""))
	dir := resolved
	for dir != "/" {
		if s, err := os.Stat(dir); err == nil && s.IsDir() {
			break
		}
		dir = filepath.Dir(dir)
	}
	return recoverSpelling(dir, resolved)
}

func recoverSpelling(dir, resolved string) string {
	f, err := os.Open(dir)
	if err != nil {
		return resolved
	}
	defer f.Close()
	return canonicalDirectory(f.Fd(), dir, resolved)
}

func canonicalDirectory(fd uintptr, dir, resolved string) string {
	var buf [1024]byte // Darwin MAXPATHLEN, including the terminator.
	_, _, err := syscall.Syscall(syscall.SYS_FCNTL, fd, syscall.F_GETPATH, uintptr(unsafe.Pointer(&buf[0])))
	if err != 0 {
		return resolved
	}
	actual, _, _ := bytes.Cut(buf[:], []byte{0})
	return filepath.Join(string(actual), strings.TrimPrefix(resolved, dir))
}

func VerifyCurrentSnapshot(runtimeRoot string) error {
	resolved := ResolvePath(runtimeRoot)
	if filepath.Base(resolved) != "bbx-runtime" {
		return nil
	}
	release := filepath.Dir(resolved)
	current := filepath.Join(filepath.Dir(release), "current")
	if active, err := filepath.EvalSymlinks(current); err != nil || active != release {
		return vocab.NewError("release", "STALE_SNAPSHOT", "Retry through releases/current")
	}
	return nil
}

const (
	poolSocketName   = "pool.sock"
	maxSocketBytes   = 100
	defaultShortRoot = "/tmp"
)

func ResolvePoolSocketPath(config, shortRoot string) string {
	path := lexical(lexical(config) + "/" + poolSocketName)
	if len(path) <= maxSocketBytes {
		return path
	}
	if shortRoot == "" {
		shortRoot = defaultShortRoot
	}
	identity := fmt.Sprint(os.Getuid()) + ResolvePath(config)
	sum := sha256.Sum256([]byte(identity))
	return filepath.Join(shortRoot, fmt.Sprintf("bbx-runner-%x", sum[:8]), poolSocketName)
}

func SandboxPrefix(kind, config string) string {
	return fmt.Sprintf("%s-%x-", kind, sha256.Sum256([]byte(ResolvePath(config))))
}

func LeadBindingKey(primary, instanceID string) string {
	return fmt.Sprintf("%x", sha256.Sum256([]byte(primary+"\x00"+instanceID)))
}

func markerKind(path string) (regular, directory bool) {
	info, err := os.Stat(path)
	return err == nil && info.Mode().IsRegular(), err == nil && info.IsDir()
}

func currentWorktree(root string) string {
	for dir := root; ; dir = filepath.Dir(dir) {
		if file, directory := markerKind(filepath.Join(dir, ".git")); file || directory {
			return dir
		}
		if dir == "/" {
			return root
		}
	}
}

func relativeTo(dir, path string) string {
	if filepath.IsAbs(path) {
		return path
	}
	return dir + "/" + path
}

// ResolvePrimaryWorktree follows Git's relative or absolute pointer files.
func ResolvePrimaryWorktree(repo string) (string, error) {
	dir := currentWorktree(ResolvePath(repo))
	marker := filepath.Join(dir, ".git")
	if file, _ := markerKind(marker); !file {
		return dir, nil
	}
	data, err := os.ReadFile(marker)
	if err != nil {
		return "", err
	}
	target, ok := strings.CutPrefix(strings.TrimRight(string(data), "\r\n"), "gitdir: ")
	if !ok || target == "" {
		return "", fmt.Errorf("Invalid gitfile: %s", marker)
	}
	gitdir := relativeTo(dir, target)
	common := gitdir + "/commondir"
	if file, _ := markerKind(common); !file {
		return dir, nil
	}
	data, err = os.ReadFile(common)
	if err != nil {
		return "", err
	}
	path := strings.TrimRight(string(data), "\r\n")
	if path == "" {
		return "", fmt.Errorf("Empty commondir: %s", common)
	}
	return filepath.Dir(ResolvePath(relativeTo(gitdir, path))), nil
}
