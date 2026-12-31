package worktree_occ

import (
	"bytes"
	"cmp"
	"context"
	"errors"
	"maps"
	"os"
	"os/exec"
	"slices"
	"strings"

	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

const RefRoot = "refs/bbx/v10"

type GitOptions struct {
	Input     []byte
	Env       map[string]string
	Unchecked bool
}

type GitResult struct {
	Stdout, Stderr []byte
	ReturnCode     int
}

type WorktreeEntry struct {
	Path, Branch string
	Locked       bool
}

func GitEnv(extra map[string]string) map[string]string {
	base := make(map[string]string)
	for _, key := range []string{"PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "TZ"} {
		if value, present := os.LookupEnv(key); present {
			base[key] = value
		}
	}
	env := runtimeenv.CleanGitEnv(base)
	env["GIT_CONFIG_GLOBAL"] = os.DevNull
	env["GIT_CONFIG_NOSYSTEM"] = "1"
	env["GIT_GRAFT_FILE"] = os.DevNull
	env["GIT_TERMINAL_PROMPT"] = "0"
	env["GIT_OPTIONAL_LOCKS"] = "0"
	maps.Copy(env, extra)
	return env
}

func GitCommand(repo string, args ...string) []string {
	return append([]string{"git", "--no-replace-objects", "-C", repo, "-c", "core.hooksPath=" + os.DevNull, "-c", "core.fsmonitor=false"}, args...)
}

func gitProcess(ctx context.Context, repo string, extra map[string]string, args ...string) *exec.Cmd {
	cmd := exec.CommandContext(ctx, "git", GitCommand(repo, args...)[1:]...)
	env := GitEnv(extra)
	for _, key := range slices.Sorted(maps.Keys(env)) {
		cmd.Env = append(cmd.Env, key+"="+env[key])
	}
	return cmd
}

func gitFailure(result GitResult, command string) *vocab.BbxError {
	err := vocab.NewError("git", "GIT_FAILED", cmp.Or(strings.TrimSpace(string(result.Stderr)), command))
	err.ExitCode = result.ReturnCode
	return err
}

// RunGit preserves stdout bytes, diagnostics and the actual exit code.
// Unchecked allows Git's documented status codes, never a launch failure.
func RunGit(repo string, opts GitOptions, args ...string) (GitResult, error) {
	cmd := gitProcess(context.Background(), repo, opts.Env, args...)
	var stdout, stderr bytes.Buffer
	cmd.Stdin = bytes.NewReader(opts.Input)
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	err := cmd.Run()
	res := GitResult{stdout.Bytes(), stderr.Bytes(), cmd.ProcessState.ExitCode()}
	var exit *exec.ExitError
	if err != nil && !errors.As(err, &exit) {
		return res, vocab.NewError("git", "GIT_FAILED", err.Error())
	}
	if res.ReturnCode != 0 && !opts.Unchecked {
		return res, gitFailure(res, args[0])
	}
	return res, nil
}

func Git(repo string, args ...string) (GitResult, error) { return RunGit(repo, GitOptions{}, args...) }

func Output(repo string, args ...string) ([]byte, error) {
	result, err := Git(repo, args...)
	return result.Stdout, err
}

func Line(repo string, args ...string) (string, error) {
	out, err := Output(repo, args...)
	return strings.TrimSuffix(string(out), "\n"), err
}

func StagedRef(runID, sliceID string) string   { return RefRoot + "/staged/" + runID + "/" + sliceID }
func ImportedRef(runID, sliceID string) string { return RefRoot + "/imported/" + runID + "/" + sliceID }

func Head(repo string) (string, error) {
	oid, err := Line(repo, "rev-parse", "--verify", "HEAD^{commit}")
	if err != nil {
		return "", err
	}
	parsed, err := vocab.ParseCommitOID(oid, "git")
	return string(parsed), err
}

func RefOID(repo, ref string) (string, error) {
	record, err := Line(repo, "for-each-ref", "--count=1", "--format=%(refname)%00%(symref)%00%(objectname)", "--", ref)
	if err != nil {
		return "", err
	}
	name, rest, _ := strings.Cut(record, "\x00")
	if record != "" && name == ref {
		symbolic, oid, _ := strings.Cut(rest, "\x00")
		if symbolic != "" {
			return "", vocab.NewError("git", "SYMBOLIC_REF_DENY", ref)
		}
		parsed, err := vocab.ParseCommitOID(oid, "git")
		return string(parsed), err
	}
	// for-each-ref omits dangling symbolic refs.
	res, err := RunGit(repo, GitOptions{Unchecked: true}, "symbolic-ref", "--no-recurse", "-q", ref)
	if err == nil && res.ReturnCode == 0 {
		return "", vocab.NewError("git", "SYMBOLIC_REF_DENY", ref)
	}
	return "", err
}

func gitPredicate(repo string, args ...string) (bool, error) {
	result, err := RunGit(repo, GitOptions{Unchecked: true}, args...)
	if err == nil && result.ReturnCode != 0 && result.ReturnCode != 1 {
		return false, gitFailure(result, args[0])
	}
	return result.ReturnCode == 0, err
}

func CommitExists(repo, oid string) (bool, error) {
	return gitPredicate(repo, "rev-parse", "--verify", "--quiet", oid+"^{commit}")
}

func Ancestor(repo, older, newer string) (bool, error) {
	return gitPredicate(repo, "merge-base", "--is-ancestor", older, newer)
}

func OptionalAncestor(repo, older, newer string) (bool, error) {
	for _, oid := range []string{older, newer} {
		if ok, err := CommitExists(repo, oid); err != nil || !ok {
			return false, err
		}
	}
	return Ancestor(repo, older, newer)
}

func MergeTree(repo string, replay bool, args ...string) (GitResult, error) {
	var config []string
	if replay {
		config = []string{"-c", "merge.renormalize=false"}
	}
	config = append(config, "-c", "diff.algorithm=histogram", "merge-tree", "--write-tree", "--no-messages")
	return RunGit(repo, GitOptions{Unchecked: true}, append(config, args...)...)
}

func DiffPaths(repo string, revisions ...string) ([]string, error) {
	args := []string{"diff", "--no-ext-diff", "--no-renames", "--ignore-submodules=none", "--name-only", "-z"}
	out, err := Output(repo, append(append(args, revisions...), "--")...)
	return nulPaths(out), err
}

func nulPaths(out []byte) []string {
	var paths []string
	for p := range strings.SplitSeq(string(out), "\x00") {
		if p != "" {
			paths = append(paths, p)
		}
	}
	return paths
}

func Worktrees(repo string) ([]WorktreeEntry, error) {
	out, err := Output(repo, "worktree", "list", "--porcelain", "-z")
	if err != nil {
		return nil, err
	}
	var entries []WorktreeEntry
	for record := range strings.SplitSeq(string(out), "\x00\x00") {
		fields := map[string]string{}
		for item := range strings.SplitSeq(record, "\x00") {
			key, value, _ := strings.Cut(item, " ")
			fields[key] = value
		}
		if path, ok := fields["worktree"]; ok {
			_, locked := fields["locked"]
			entries = append(entries, WorktreeEntry{runtimeenv.ResolveCanonicalPath(path), fields["branch"], locked})
		}
	}
	return entries, nil
}

func PublishRef(repo, ref, oid string) error {
	old, err := RefOID(repo, ref)
	if err != nil || old == oid {
		return err
	}
	_, err = Git(repo, "update-ref", "--no-deref", ref, oid, cmp.Or(old, strings.Repeat("0", len(oid))))
	return err
}
