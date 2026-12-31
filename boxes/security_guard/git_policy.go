package securityguard

import (
	"errors"
	"io"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

const (
	mergeAttributeFailure = "Git merge attributes cannot be verified."
	mergeHeadFailure      = "Git MERGE_HEAD must be an ancestor of the frozen base branch."
)

// A merge inspection issues only read queries after validating each preceding
// response. Preserve the first failure, including any paths yielded before it.
type mergeInspection struct {
	probe gitProbe
	err   error
}

func (m *mergeInspection) read(args ...string) []string {
	if m.err != nil {
		return nil
	}
	var out []string
	out, m.err = m.probe.paths(args...)
	return out
}

func (m *mergeInspection) text(args ...string) string {
	lines := m.read(args...)
	if len(lines) != 1 {
		if m.err == nil {
			m.err = errors.New("Git write paths cannot be verified.")
		}
		return ""
	}
	return strings.TrimSuffix(lines[0], "\n")
}

func validateMergeAttributes(names, values []string) error {
	if len(values) != 6*len(names) {
		return errors.New(mergeAttributeFailure)
	}
	for i, name := range names {
		entry := values[i*6 : i*6+6]
		if entry[0] != name || entry[1] != "filter" || entry[3] != name || entry[4] != "merge" {
			return errors.New(mergeAttributeFailure)
		}
		if !slices.Contains([]string{"unset", "unspecified"}, entry[2]) || !slices.Contains([]string{"set", "unset", "unspecified", "text", "binary", "union"}, entry[5]) {
			return errors.New("External Git filter or merge attributes are outside the branch policy.")
		}
	}
	return nil
}

func (m *mergeInspection) checkAttributes(paths map[string]struct{}, sources ...string) error {
	names := slices.Sorted(maps.Keys(paths))
	probe := m.probe
	for _, name := range names {
		probe.stdin = append(append(probe.stdin, name...), 0)
	}
	for _, source := range sources {
		cmd := []string{"check-attr", "-z", "--stdin"}
		if source != "" {
			cmd = append(cmd, source)
		}
		values, err := probe.paths(append(cmd, "filter", "merge")...)
		if err != nil {
			return err
		}
		if err := validateMergeAttributes(names, values); err != nil {
			return err
		}
	}
	return nil
}

func verifyMergeHead(probe gitProbe, file, baseRef string) error {
	f, err := os.Open(file)
	if err != nil {
		return errors.New(mergeHeadFailure)
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, 66))
	target := strings.TrimSuffix(string(data), "\n")
	if err != nil || !vocab.CommitOIDRE.MatchString(target) {
		return errors.New(mergeHeadFailure)
	}
	if _, err := probe.paths("merge-base", "--is-ancestor", target, baseRef); err != nil {
		return errors.New(mergeHeadFailure)
	}
	return nil
}

func mergeDiffFlags() []string { return append(gitDiffFlags(), "--ignore-submodules=none") }

func (m *mergeInspection) resume(paths map[string]struct{}, continuing bool, baseRef string) ([]string, error) {
	if err := m.checkAttributes(paths, "", "--cached", "--source=HEAD"); err != nil {
		return nil, err
	}
	stash := m.text("rev-parse", "--path-format=absolute", "--git-path", "MERGE_AUTOSTASH")
	if _, err := os.Lstat(stash); err == nil {
		return nil, errors.New("Git merge autostash is outside the branch policy.")
	}
	if continuing {
		file := m.text("rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD")
		if err := verifyMergeHead(m.probe, file, baseRef); err != nil {
			return nil, err
		}
	}
	changes := m.read(append(mergeDiffFlags(), "--cached", "--")...)
	changes = append(changes, m.read(append(mergeDiffFlags(), "--")...)...)
	return changes, m.err
}

func parseMergeTree(output []string) (string, []string, error) {
	if len(output) == 0 || !vocab.CommitOIDRE.MatchString(output[0]) {
		return "", nil, errors.New("Git merge result tree cannot be verified.")
	}
	var conflicts []string
	for _, entry := range output[1:] {
		_, path, ok := strings.Cut(entry, "\t")
		if !ok || path == "" {
			return "", nil, errors.New("Git merge conflict paths cannot be verified.")
		}
		conflicts = append(conflicts, path)
	}
	return output[0], conflicts, nil
}

// merge-tree may write result objects. Give it a private object directory and
// read-only access to existing objects via the same alternates file as BBX.
func createMergeStore(root, objects string) (string, error) {
	if strings.Contains(objects, "\n") {
		return "", errors.New("Git object directory cannot be verified.")
	}
	if err := os.MkdirAll(root, 0700); err != nil {
		return "", err
	}
	return os.MkdirTemp(root, "bbx-merge-probe-")
}

func populateMergeStore(dir, objects string) error {
	info := filepath.Join(dir, "info")
	if err := os.Mkdir(info, 0700); err != nil {
		return err
	}
	return os.WriteFile(filepath.Join(info, "alternates"), []byte(objects+"\n"), 0600)
}

func (m *mergeInspection) inspectResult(tree string, changed []string, paths map[string]struct{}, sources []string) error {
	generated := map[string]struct{}{}
	for _, name := range changed {
		if _, ok := paths[name]; !ok {
			generated[name] = struct{}{}
		}
	}
	if len(generated) > 0 {
		original := mergeInspection{probe: gitProbe{dir: m.probe.dir}}
		if err := original.checkAttributes(generated, sources...); err != nil {
			return err
		}
		maps.Copy(paths, generated)
	}
	return m.checkAttributes(paths, "--source="+tree)
}

func (m *mergeInspection) simulate(target string, paths map[string]struct{}, sources []string) (changes []string, err error) {
	objects := m.text("rev-parse", "--path-format=absolute", "--git-path", "objects")
	if m.err != nil {
		return nil, m.err
	}
	root, err := runtimeenv.ResolveCacheDir("bbx-guard", nil)
	var dir string
	if err == nil {
		dir, err = createMergeStore(root, objects)
	}
	if err != nil {
		return nil, err
	}
	defer func() { err = errors.Join(err, os.RemoveAll(dir)) }()
	local := mergeInspection{probe: gitProbe{dir: m.probe.dir, objectDirectory: dir, allowConflicts: true}}
	return local.runMergeTree(target, objects, paths, sources)
}

func (m *mergeInspection) runMergeTree(target, objects string, paths map[string]struct{}, sources []string) ([]string, error) {
	if err := populateMergeStore(m.probe.objectDirectory, objects); err != nil {
		return nil, err
	}
	out := m.read("merge-tree", "--write-tree", "--no-messages", "-z", "HEAD", target)
	return m.inspectMergeTree(out, paths, sources)
}

func (m *mergeInspection) inspectMergeTree(out []string, paths map[string]struct{}, sources []string) ([]string, error) {
	tree, conflicts, err := parseMergeTree(out)
	if m.err != nil || err != nil {
		return nil, errors.Join(m.err, err)
	}
	m.probe.allowConflicts = false
	changes := m.read(append(mergeDiffFlags(), "HEAD", tree, "--")...)
	if m.err != nil {
		return nil, m.err
	}
	changes = append(changes, conflicts...)
	if err := m.inspectResult(tree, changes, paths, sources); err != nil {
		return nil, err
	}
	return changes, nil
}
func (m *mergeInspection) preview(paths map[string]struct{}, baseRef string) ([]string, error) {
	symbolic := m.text("rev-parse", "--symbolic-full-name", "--verify", "--end-of-options", vocab.ShortBranchName(baseRef))
	if symbolic != baseRef {
		return nil, errors.New("Git merge target must resolve to the frozen base branch.")
	}
	target := m.text("rev-parse", "--verify", baseRef+"^{commit}")
	maps.Copy(paths, flagSet(m.read("ls-tree", "-r", "--name-only", "-z", target)...))
	sources := []string{"", "--cached", "--source=" + target}
	if err := m.checkAttributes(paths, sources...); err != nil {
		return nil, err
	}
	bases := m.text("merge-base", "--all", "HEAD", target)
	var changes []string
	for _, base := range strings.Fields(bases) {
		changes = append(changes, m.read(append(mergeDiffFlags(), base, target, "--")...)...)
	}
	simulated, err := m.simulate(target, paths, sources)
	return append(changes, simulated...), err
}

func gitMergeChangedPaths(boundary string, args []string, baseRef string, options []string) ([]string, error) {
	if _, err := os.Lstat(filepath.Join(boundary, ".git")); err != nil {
		return nil, errors.New("Git merge requires a registered Git checkout.")
	}
	m := mergeInspection{probe: gitProbe{dir: boundary}}
	ref := m.text("symbolic-ref", "--quiet", "HEAD")
	continuing := slices.Equal(args, []string{"--continue"})
	if !gitMergeConfigIsSafe(boundary, ref, continuing, true, options) {
		return nil, errors.New("Check merge options and disable hooks with git -c core.hooksPath=/dev/null merge ...")
	}
	m.probe.missingOK = true
	values := m.read("config", "--get-regexp", `^(pull\.twohead|merge\.(autostash|renormalize|default|.+\.driver))$`)
	if len(values) != 0 {
		return nil, errors.New("Git merge configuration is outside the branch policy.")
	}
	m.probe.missingOK = false
	paths := flagSet(m.read("ls-files", "--cached", "-z")...)
	maps.Copy(paths, flagSet(m.read("ls-tree", "-r", "--name-only", "-z", "HEAD")...))
	if m.err != nil {
		return nil, m.err
	}
	if continuing || slices.Equal(args, []string{"--abort"}) {
		return m.resume(paths, continuing, baseRef)
	}
	return m.preview(paths, baseRef)
}

func inspectGitOperands(context BranchCommand, sub, cwd string, operands []string, inspect bool) (string, error) {
	for _, operand := range operands {
		target, err := Absolute(operand, cwd, context.Paths.Home)
		if err != nil {
			return "", err
		}
		reason, err := branchWriteDenial(target, context.Boundary, context.Paths, context.Scope, false)
		if reason == outsideAllow && inspect && sub == "add" {
			if info, err := os.Stat(target); err == nil && info.IsDir() {
				continue
			}
		}
		if err != nil || reason != "" {
			return reason, err
		}
	}
	return "", nil
}

func BranchGitDenial(parsed ParsedSegment, context BranchCommand) (string, error) {
	sub, args, options := parsed.GitSubcommand, parsed.GitArgs, parsed.GitOptions
	cwd, err := branchGitCWD(options, parsed.CommandCWD, context.Boundary, context.Paths)
	if err != nil {
		return "", err
	}
	if gitExternalOption(args) || sub == "cat-file" && (slices.Contains(args, "--filters") || slices.Contains(args, "--follow-symlinks")) {
		return "Git execution options are outside the branch policy.", nil
	}
	if _, read := gitRead[sub]; read {
		if context.Mode == "repo_readonly" && sub == "status" && !slices.Contains(options, "--no-optional-locks") {
			return "Repository status requires git --no-optional-locks status.", nil
		}
		return "", nil
	}
	if _, write := childGitWrites[sub]; context.Mode != "child_wt" || !write {
		return "Git operation is outside the branch policy.", nil
	}
	operands, source, err := branchGitPaths(sub, args, context.BaseRef, parsed.LiteralPathspecs())
	if err != nil {
		return "", err
	}
	_, statErr := os.Lstat(filepath.Join(context.Boundary, ".git"))
	inspect := len(context.Scope.Reserved) > 0 || (len(context.Scope.Protect) > 0 || context.Scope.Role == guard.RoleDeputy) && statErr == nil
	if reason, err := inspectGitOperands(context, sub, cwd, operands, inspect); reason != "" || err != nil {
		return reason, err
	}
	var changed []string
	if sub == "merge" {
		changed, err = gitMergeChangedPaths(context.Boundary, args, context.BaseRef, options)
	} else if inspect {
		changed, err = changedGitPaths(sub, args, cwd, context.Boundary, operands, source)
	}
	for _, path := range changed {
		if reason, err := branchWriteDenial(lexicalJoin(context.Boundary, path), context.Boundary, context.Paths, context.Scope, false); reason != "" || err != nil {
			return reason, err
		}
	}
	return "", err
}
