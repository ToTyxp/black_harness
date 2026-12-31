package securityguard

import (
	"maps"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"

	"bbx-go/contracts/primitives/runtimeenv"
)

// ParsedSegment is a snapshot of one command after visible wrappers.
type ParsedSegment struct {
	Segment                                ShellCommand
	Words                                  []string
	CommandCWD, Program                    string
	Args                                   []string
	GitSubcommand                          string
	GitArgs, GitOptions, ShellArgv, Script []string
	BBX                                    bool
}

func (p ParsedSegment) BBXSubcommand() string {
	if p.BBX && len(p.Script) > 1 {
		return p.Script[1]
	}
	return ""
}
func (p ParsedSegment) LiteralPathspecs() bool {
	for _, opt := range GitOptions(p.GitOptions) {
		if opt.Name == "--literal-pathspecs" {
			return true
		}
	}
	return false
}
func (p ParsedSegment) NestedShell() bool {
	return IsShell(p.Program) && len(p.Args) >= 2 && IsShellEval(p.Args[0])
}

var (
	embeddedPath  = regexp.MustCompile(`(?:^|[` + spaceChars + `'"\x60(,])((?:/|~/|\.\.?/|\$\{?[A-Za-z_])[^'"\x60` + spaceChars + `(),;]+)`)
	pathVariable  = regexp.MustCompile(`\$(?:\{[^}]*\}|[A-Za-z0-9_]+)`)
	percentEscape = regexp.MustCompile(`%(?:[a-fA-F0-9]{2})?`)
)

// Inspect only variables actually named by the operand. Unknown names remain
// visible to the caller's policy. Do not pass the host environment to children.
func expandPathVariables(value string) string {
	return pathVariable.ReplaceAllStringFunc(value, func(token string) string {
		name := strings.TrimSuffix(strings.TrimPrefix(token[1:], "{"), "}")
		if expanded, ok := os.LookupEnv(name); ok {
			return expanded
		}
		return token
	})
}

// PathCandidates returns all visible path interpretations of an operand.
func PathCandidates(word, cwd, home string) ([]string, error) {
	if word == "" {
		return nil, nil
	}
	values := map[string]bool{word: true}
	for _, part := range strings.Split(word, "=")[1:] {
		if part != "" {
			values[part] = true
		}
	}
	for _, match := range embeddedPath.FindAllStringSubmatch(word, -1) {
		values[match[1]] = true
	}
	for _, value := range slices.Collect(maps.Keys(values)) {
		expanded := expandPathVariables(value)
		values[expanded] = true
		if strings.HasPrefix(expanded, "file://") {
			// urllib.parse.unquote leaves malformed percent escapes visible.
			escaped := percentEscape.ReplaceAllStringFunc(expanded, func(token string) string {
				if token == "%" {
					return "%25"
				}
				return token
			})
			u, err := url.Parse(escaped)
			if err != nil {
				return nil, err
			}
			values[u.Path] = true
		}
		if prefix, suffix, ok := strings.Cut(expanded, "{"); ok && strings.Contains(expanded, "}") {
			options, tail, _ := strings.Cut(suffix, "}")
			for _, option := range strings.Split(options, ",") {
				values[prefix+option+tail] = true
			}
		}
	}
	paths := make(map[string]bool)
	for value := range values {
		name, err := Absolute(value, cwd, home)
		if err != nil {
			return nil, err
		}
		paths[name] = true
	}
	return slices.Sorted(maps.Keys(paths)), nil
}

func (p ParsedSegment) OperandPaths(cwd, gitCWD string, paths ProtectedPaths) ([]string, error) {
	count := len(p.Segment.Words)
	settings := map[int]bool{}
	for _, opt := range GitOptions(p.GitOptions) {
		if opt.DisablesHooks() {
			settings[count-len(p.Args)+opt.Index+1] = true
		}
	}
	var result []string
	for i, word := range p.Segment.Words {
		if settings[i] {
			continue
		}
		base := p.CommandCWD
		if i < count-len(p.Words) {
			base = cwd
		} else if p.GitSubcommand != "" && i >= count-len(p.GitArgs) {
			base = gitCWD
		}
		candidates, err := PathCandidates(word, base, paths.Home)
		if err != nil {
			return nil, err
		}
		result = append(result, candidates...)
	}
	return result, nil
}

func ProgramName(word, cwd, home string) (string, error) {
	if !strings.Contains(word, "/") {
		value := expandPathVariables(word)
		return value[strings.LastIndexByte(value, '/')+1:], nil
	}
	abs, err := Absolute(word, cwd, home)
	if err != nil {
		return "", err
	}
	return filepath.Base(runtimeenv.ResolvePath(abs)), nil
}

func isBBXName(name string) bool {
	return name == "bbx" || name == "bbx.py" || name == "bbx_cli.py"
}

func ParseSegment(segment ShellCommand, words []string, cwd string, paths ProtectedPaths) (ParsedSegment, error) {
	p := ParsedSegment{Segment: segment, Words: slices.Clone(words), CommandCWD: cwd}
	if len(words) == 0 {
		return p, nil
	}
	program, err := ProgramName(words[0], cwd, paths.Home)
	if err != nil {
		return ParsedSegment{}, err
	}
	p.Program, p.Args = program, p.Words[1:]
	if program == "git" {
		p.GitSubcommand, p.GitArgs, p.GitOptions = GitInvocation(p.Args)
	}
	if IsShell(program) {
		for _, arg := range p.Args {
			if !strings.HasPrefix(arg, "-") {
				p.ShellArgv = append(p.ShellArgv, arg)
			}
		}
	}
	argv := p.Words
	if len(p.ShellArgv) > 0 {
		argv = p.ShellArgv
	}
	script, interpreter := BBXWords(argv)
	if interpreter != "" && len(script) >= 2 && script[0] == "-m" && script[1] == "assembly.bbx_cli" {
		script = append([]string{"bbx_cli.py"}, script[2:]...)
	}
	p.Script = script
	if len(script) > 0 {
		name, err := ProgramName(script[0], cwd, paths.Home)
		if err != nil {
			return ParsedSegment{}, err
		}
		p.BBX = isBBXName(filepath.Base(script[0])) || isBBXName(name)
	}
	return p, nil
}
