// Package release builds immutable BBX plugin pairs and switches the active pair
// under the release, OCC-writer and process-launch locks, in that order.
package release

import (
	"archive/zip"
	"bytes"
	"context"
	"errors"
	"fmt"
	"io/fs"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"

	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

const (
	runtimeBundle   = "bbx-runtime"
	conductorBundle = "bbx-conductor"
)

func binaries() []string {
	return []string{"bbx", "bbx-mcp", "bbx-pool-daemon", "bbx-job-host", "bbx-runtime-hook", "bbx-codex-hook", "bbx-codex-mode"}
}

func hookFiles() []string {
	return []string{"hooks/pre-commit", "hooks/commit-msg", "boxes/worktree_occ/hooks/pre-commit", "boxes/worktree_occ/hooks/commit-msg"}
}

func buildEnv() []string {
	env := []string{"CGO_ENABLED=0", "GOTOOLCHAIN=local", "GOENV=off", "GOFLAGS=-mod=readonly -buildvcs=false", "GOWORK=off", "GOPROXY=off",
		"GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL=" + os.DevNull, "GIT_OPTIONAL_LOCKS=0"}
	for _, key := range []string{"PATH", "HOME", "TMPDIR", "GOCACHE", "GOMODCACHE", "GOPATH"} {
		if value, ok := os.LookupEnv(key); ok {
			env = append(env, key+"="+value)
		}
	}
	return env
}

func output(cmd *exec.Cmd) ([]byte, error) {
	var diagnostic bytes.Buffer
	cmd.Stderr = &diagnostic
	result, err := cmd.Output()
	if err != nil {
		return nil, fmt.Errorf("%s: %w: %s", cmd.Path, err, diagnostic.String())
	}
	return result, nil
}

func git(repo string, args ...string) ([]byte, error) {
	cmd := exec.Command("git", append([]string{"--no-replace-objects"}, args...)...)
	cmd.Dir = repo
	cmd.Env = buildEnv()
	return output(cmd)
}

// CopyFS rejects non-regular entries. The archive is fixed by object ID and
// never receives the caller's index or uncommitted files.
func extractCommit(repo, oid, destination string) error {
	actual, err := git(repo, "rev-parse", "--verify", oid+"^{commit}")
	if err != nil || !strings.EqualFold(strings.TrimSpace(string(actual)), oid) {
		return vocab.NewError("release", "COMMIT_NOT_FOUND", fmt.Sprintf("Commit %s does not exist in %s", oid, repo))
	}
	return extractArchive(repo, oid, destination)
}

func extractArchive(repo, oid, destination string) error {
	archive, err := git(repo, "archive", "--format=zip", oid)
	if err != nil {
		return vocab.NewError("release", "GIT_ARCHIVE_FAILED", err.Error())
	}
	return unpack(archive, destination)
}

func unpack(data []byte, destination string) error {
	src, err := zip.NewReader(bytes.NewReader(data), int64(len(data)))
	if err != nil {
		return err
	}
	return os.CopyFS(destination, src)
}

func compile(ctx context.Context, repo, out string) error {
	args := []string{"build", "-trimpath", "-o", out + string(os.PathSeparator)}
	for _, entry := range append(binaries(), "bbx-git-hook", "bbx-release") {
		args = append(args, "./assembly/cmd/"+entry)
	}
	cmd := exec.CommandContext(ctx, "go", args...)
	cmd.Dir = repo
	cmd.Env = buildEnv()
	_, err := output(cmd)
	return err
}

func installCommands(out, runtime string) error {
	links := make(map[string]string)
	for _, name := range binaries() {
		links["bin/"+name] = name
	}
	for _, hook := range hookFiles() {
		links[hook] = "bbx-git-hook"
	}
	for _, path := range slices.Sorted(maps.Keys(links)) {
		dest := filepath.Join(runtime, path)
		if err := os.MkdirAll(filepath.Dir(dest), 0755); err != nil {
			return err
		}
		if err := os.Link(filepath.Join(out, links[path]), dest); err != nil {
			return err
		}
	}
	return nil
}

func checkSource(repo string) error {
	for _, name := range []string{"boxes/posthoc_steward", "boxes/arch_atlas", "contracts/atlas_contract.py", "assembly/steward_cli.py"} {
		if _, err := os.Lstat(filepath.Join(repo, name)); !errors.Is(err, fs.ErrNotExist) {
			return vocab.NewError("release", "LEGACY_POSTHOC_SOURCE", "Refusing legacy post-hoc source: "+name)
		}
	}
	return nil
}

func stageSnapshot(ctx context.Context, source, stage string) error {
	if err := checkSource(source); err != nil {
		return err
	}
	root := stage
	out := filepath.Join(stage, ".build", "out")
	if err := os.CopyFS(filepath.Join(root, conductorBundle), os.DirFS(filepath.Join(source, "boxes/conductor"))); err != nil {
		return fmt.Errorf("copy bbx-conductor: %w", err)
	}
	if err := compile(ctx, source, out); err != nil {
		return err
	}
	return finishSnapshot(ctx, source, root, out)
}

func finishSnapshot(ctx context.Context, source, root, out string) error {
	runtime := filepath.Join(root, runtimeBundle)
	if err := installCommands(out, runtime); err != nil {
		return err
	}
	// The pinned compiler input owns the policy data, including when this
	// publishing process was built from a different commit.
	target := exec.CommandContext(ctx, filepath.Join(out, "bbx-release"), "--write-policy-dir", runtime)
	target.Dir = source
	target.Env = buildEnv()
	if _, err := output(target); err != nil {
		return err
	}
	if err := writeMetadata(runtime); err != nil {
		return err
	}
	// Freeze a sibling of the final snapshot. Renaming an immutable directory
	// across two parents would require changing its parent entry on macOS.
	if err := atomicio.RemoveTreeOwned(filepath.Join(root, ".build")); err != nil {
		return err
	}
	if err := filepath.WalkDir(root, freeze(root)); err != nil {
		return err
	}
	return ValidateReleaseSnapshot(root)
}

func executableEntry(root, path string) bool {
	runtime := filepath.Join(root, runtimeBundle)
	relative := strings.TrimPrefix(path, runtime+"/")
	return slices.Contains(hookFiles(), relative) || strings.HasPrefix(relative, "bin/") && slices.Contains(binaries(), strings.TrimPrefix(relative, "bin/"))
}

func freeze(root string) fs.WalkDirFunc {
	return func(path string, entry fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if !entry.IsDir() && !entry.Type().IsRegular() {
			return fmt.Errorf("Non-regular release entry: %s", path)
		}
		mode := fs.FileMode(0444)
		if entry.IsDir() || executableEntry(root, path) {
			mode = 0555
		}
		return os.Chmod(path, mode)
	}
}

func buildLock(dir, oid string, blocking bool) (*os.File, error) {
	return atomicio.FileLock(filepath.Join(dir, ".build-"+oid+".lock"), blocking)
}

func BuildReleaseSnapshot(repoRoot, releasesDir, targetSHA string, fromGit bool) (string, error) {
	return build(context.Background(), repoRoot, releasesDir, targetSHA, fromGit)
}

func build(ctx context.Context, repoRoot, releasesDir, targetSHA string, fromGit bool) (string, error) {
	sha, err := vocab.ParseCommitOID(targetSHA, "release")
	if err != nil {
		return "", err
	}
	oid := string(sha)
	dir := canonical(releasesDir)
	if err := os.MkdirAll(dir, 0755); err != nil {
		return "", err
	}
	lock, err := buildLock(dir, oid, true)
	if err != nil {
		return "", err
	}
	defer lock.Close()
	final := filepath.Join(dir, oid)
	if _, err := os.Lstat(final); !errors.Is(err, fs.ErrNotExist) {
		return final, ValidateReleaseSnapshot(final)
	}
	stage, err := os.MkdirTemp(dir, ".staging-"+oid+"-")
	if err != nil {
		return "", err
	}
	defer atomicio.RemoveTreeOwned(stage)
	source := runtimeenv.ResolveCanonicalPath(repoRoot)
	if fromGit {
		source = filepath.Join(stage, ".build", "source")
		if err := extractCommit(repoRoot, oid, source); err != nil {
			return "", err
		}
	}
	if err := stageSnapshot(ctx, source, stage); err != nil {
		return "", err
	}
	return publishSnapshot(stage, final)
}

func canonical(path string) string {
	return runtimeenv.ResolvePath(runtimeenv.ExpandHostPath(path, nil, ""))
}

func publishSnapshot(stage, final string) (string, error) {
	if err := os.Rename(stage, final); err != nil {
		return "", err
	}
	return final, ValidateReleaseSnapshot(final)
}
