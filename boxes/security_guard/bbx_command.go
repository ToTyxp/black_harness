package securityguard

import (
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"

	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/runtimeenv"
)

var (
	pythonProgram = regexp.MustCompile(`^python(?:[0-9]+(?:\.[0-9]+)?)?$`)
	pythonFlags   = regexp.MustCompile(`^-[BEISs]+$`)
)

type BBXInvocation struct {
	Parsed            *guard.ExtractedBbxCommand
	EntryPaths        []string
	RepoOperand       string
	Trusted, Prefixed bool
}

// Legacy invocations remain visible to restrictions. The Go release has no
// trusted interpreter or executable Python entry.
func BBXWords(words []string) (script []string, interpreter string) {
	if len(words) == 0 || !pythonProgram.MatchString(filepath.Base(words[0])) {
		return words, ""
	}
	script = words[1:]
	for len(script) > 0 && pythonFlags.MatchString(script[0]) {
		script = script[1:]
	}
	if len(script) > 0 && script[0] == "--" {
		script = script[1:]
	}
	return script, words[0]
}

func releaseEntry(path, releases string) bool {
	rel, ok := strings.CutPrefix(path, releases+"/")
	snapshot, entry, found := strings.Cut(rel, "/")
	return ok && found && snapshot != "" && entry == "bbx-runtime/bin/bbx"
}

func trustedEntry(raw, home string) bool {
	if !filepath.IsAbs(raw) || !filepath.IsAbs(home) {
		return false
	}
	resolved, err := filepath.EvalSymlinks(raw)
	if err != nil {
		return false
	}
	if info, err := os.Stat(resolved); err != nil || !info.Mode().IsRegular() {
		return false
	}
	path := filepath.Clean(raw)
	realHome := runtimeenv.ResolvePath(home)
	if rel, ok := strings.CutPrefix(path, home+"/"); ok {
		path = filepath.Join(realHome, rel)
	}
	installed := runtimeenv.ExpandHostUser(runtimeenv.DefaultPluginsDir, realHome) + "/bbx-runtime/bin/bbx"
	releases := runtimeenv.ExpandHostUser(guardpolicy.GetGuardPolicy().Paths.RunsRoot, realHome) + "/releases"
	if releaseEntry(path, releases) {
		return resolved == path || strings.HasPrefix(path, releases+"/current/") && releaseEntry(resolved, runtimeenv.ResolvePath(releases))
	}
	return path == installed && (resolved == path || releaseEntry(resolved, runtimeenv.ResolvePath(releases)))
}

func parseOperands(argv []string) *guard.ExtractedBbxCommand {
	if grammar.IsHelp(argv) {
		help := guard.NewExtractedBbxCommand("help")
		return &help
	}
	name := argv[1]
	spec, found := grammar.Lookup(name)
	if !found {
		return nil
	}
	options, positionals := grammar.ParseSubcommandArgs(name, argv[2:])
	if options == nil {
		return nil
	}
	required := 0
	operands := spec.Operands()
	for _, arg := range operands {
		if arg.Required {
			required++
		}
	}
	if len(positionals) < required || len(positionals) > len(operands) {
		return nil
	}
	values := make(map[string]any, len(options))
	for key, value := range options {
		values[key] = value
	}
	if grammar.ValidateOptions(name, values, positionals) != nil {
		return nil
	}
	parsed := guard.NewExtractedBbxCommand(name)
	parsed.Options = options
	parsed.Positionals = append(parsed.Positionals, positionals...)
	if len(operands) > 0 && operands[0].Name == "repo" && len(positionals) > 0 {
		if positionals[0] == "" {
			return nil
		}
		parsed.RepoPath = positionals[0]
	}
	return &parsed
}

// ParseInvocation distinguishes unknown programs from recognized BBX commands
// with invalid arguments. Only the latter produce a non-nil unparsed result.
func ParseInvocation(segments []ShellCommand, cwd, home string) (*BBXInvocation, error) {
	if len(segments) != 1 || !segments[0].Literal || len(segments[0].Redirects) > 0 {
		return nil, nil
	}
	segment := segments[0]
	argv, interpreter := BBXWords(segment.Words[segment.Assignments:])
	if len(argv) < 2 || interpreter != "" {
		return nil, nil
	}
	var entry string
	if strings.Contains(argv[0], "/") {
		path, err := Absolute(argv[0], cwd, home)
		if err != nil {
			return nil, err
		}
		entry = path
	} else if path, err := exec.LookPath(argv[0]); err == nil {
		entry = path
	}
	trusted := trustedEntry(entry, home)
	if !trusted && argv[0] != "bbx" {
		return nil, nil
	}
	inv := &BBXInvocation{Trusted: trusted, Prefixed: segment.Assignments != 0, Parsed: parseOperands(argv)}
	if entry != "" {
		inv.EntryPaths = []string{entry}
	}
	if inv.Parsed != nil && inv.Parsed.RepoPath != "" {
		inv.RepoOperand = inv.Parsed.RepoPath
		path, err := Absolute(inv.RepoOperand, cwd, home)
		if err != nil {
			return nil, err
		}
		inv.Parsed.RepoPath = runtimeenv.ResolvePath(path)
	}
	return inv, nil
}

func ClassifyBBXCommand(command, cwd string) *guard.ExtractedBbxCommand {
	home := runtimeenv.ResolveHostHome(nil)
	base, err := filepath.Abs(runtimeenv.ExpandHostUser(cwd, home))
	if err != nil || strings.ContainsRune(command, 0) {
		return nil
	}
	inv, err := ParseInvocation(SplitCommands(command, home), base, home)
	if err != nil || inv == nil {
		return nil
	}
	return inv.Parsed
}
