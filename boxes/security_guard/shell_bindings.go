package securityguard

import (
	"errors"
	"maps"
	"regexp"
	"slices"
	"strings"
)

const (
	noExpansion  = escapedRune + "|" + backtickWord + `|\$\$`
	variableName = `[A-Za-z_][A-Za-z0-9_]*`
	bindingWord  = `\$(?:\{` + variableName + `\}|` + variableName + `)`
)

var (
	wordVariables   = regexp.MustCompile(quotedWord + "|" + noExpansion + "|" + bindingWord)
	doubleVariables = regexp.MustCompile(noExpansion + "|" + bindingWord)
	shellSafe       = regexp.MustCompile(`^[A-Za-z0-9_@%+=:,./-]+$`)
	quoteInDouble   = strings.NewReplacer(`"`, `\"`, `\`, `\\`, "$", "\\$", "\x60", "\\\x60")
)

type BindingVariant struct {
	Command          ShellCommand
	AssignmentExport bool
}

func boundValue(word string, env map[string]string) (string, bool) {
	if word[0] != '$' || word == "$$" {
		return "", false
	}
	name := strings.TrimSuffix(strings.TrimPrefix(word[1:], "{"), "}")
	value, ok := env[name]
	return value, ok
}

func expandBoundWord(raw string, env map[string]string) string {
	return wordVariables.ReplaceAllStringFunc(raw, func(word string) string {
		if word[0] == '"' {
			return doubleVariables.ReplaceAllStringFunc(word, func(part string) string {
				if v, ok := boundValue(part, env); ok {
					return quoteInDouble.Replace(v)
				}
				return part
			})
		}
		value, _ := boundValue(word, env)
		if value == "" || strings.IndexFunc(value, hostSpace) >= 0 || strings.ContainsAny(value, "*?[") {
			return word
		}
		if shellSafe.MatchString(value) {
			return value
		}
		return "'" + strings.ReplaceAll(value, "'", "'\"'\"'") + "'"
	})
}

func bindAssignment(raw, home string, env map[string]string) {
	value, literal := decodeWord(raw, home, false)
	name, val, _ := strings.Cut(value, "=")
	if literal {
		env[name] = val
	} else {
		delete(env, name)
	}
}

func isExport(cmd ShellCommand) bool {
	if len(cmd.Tokens) < 2 || cmd.Tokens[0].Raw != "export" || len(cmd.Redirects) != 0 {
		return false
	}
	for _, tok := range cmd.Tokens[1:] {
		if !isAssignment(tok.Raw) {
			return false
		}
	}
	return true
}

func expandSegment(cmd ShellCommand, home string, env map[string]string) BindingVariant {
	sequential := len(cmd.Words) > 0 && len(cmd.Words) == cmd.Assignments && len(cmd.Redirects) == 0
	export := isExport(cmd)
	tokens := slices.Clone(cmd.Tokens)
	for i, token := range tokens {
		if len(env) != 0 && !token.Heredoc() {
			tokens[i].Raw = expandBoundWord(token.Raw, env)
		}
		if sequential {
			bindAssignment(tokens[i].Raw, home, env)
		}
	}
	if export {
		for _, tok := range tokens[1:] {
			bindAssignment(tok.Raw, home, env)
		}
	}
	if !slices.Equal(cmd.Tokens, tokens) {
		expanded := DecodeCommand(tokens, home, cmd.Separator, cmd.Span, cmd.SyntaxOK)
		expanded.HeredocQuoted = cmd.HeredocQuoted
		cmd = expanded
	}
	return BindingVariant{cmd, export && cmd.Literal}
}

type shellState struct {
	scopes []map[string]string
	status string // "true", "false", or unknown
}

func (s shellState) current() map[string]string { return s.scopes[len(s.scopes)-1] }

func (s shellState) skipped(previous string) bool {
	return previous == "&&" && s.status == "false" || previous == "||" && s.status == "true"
}

func (s shellState) next(cmd ShellCommand, previous string, bindings map[string]string) []shellState {
	separator := cmd.Separator
	s.scopes = slices.Clone(s.scopes)
	if !s.skipped(previous) {
		if previous != "|" && separator != "|" && separator != "&" {
			s.scopes[len(s.scopes)-1] = bindings
		}
		s.status = ""
		if previous != "|" && cmd.Literal && len(cmd.Redirects) == 0 && len(cmd.Tokens) == 1 {
			if raw := cmd.Tokens[0].Raw; raw == "true" || raw == "false" {
				s.status = raw
			}
		}
	}
	if separator == "(" {
		s.scopes = append(s.scopes, s.current())
	} else if separator == ")" && len(s.scopes) > 1 {
		s.scopes = s.scopes[:len(s.scopes)-1]
	}
	if separator != "&&" && separator != "||" {
		s.status = ""
	} else if s.status == "" {
		return []shellState{{s.scopes, "true"}, {s.scopes, "false"}}
	}
	return []shellState{s}
}

func (s shellState) equal(other shellState) bool {
	return s.status == other.status && slices.EqualFunc(s.scopes, other.scopes, maps.Equal[map[string]string, map[string]string])
}

// BoundSegments follows each possible conditional path. Only explicitly
// supplied variables can expand. The host process environment is never read.
func BoundSegments(segments []ShellCommand, home string, env map[string]string) ([][]BindingVariant, error) {
	states := []shellState{{scopes: []map[string]string{env}}}
	previous := ""
	var result [][]BindingVariant
	for _, cmd := range segments {
		continuation := cmd.Separator == "\n" && (previous == "&&" || previous == "||") && len(cmd.Tokens) == 0
		var variants []BindingVariant
		var next []shellState
		for _, state := range states {
			local := make(map[string]string, len(state.current()))
			maps.Copy(local, state.current())
			expanded := expandSegment(cmd, home, local)
			if !slices.ContainsFunc(variants, func(v BindingVariant) bool { return slices.Equal(v.Command.Tokens, expanded.Command.Tokens) }) {
				variants = append(variants, expanded)
			}
			if !continuation {
				for _, candidate := range state.next(cmd, previous, local) {
					if !slices.ContainsFunc(next, candidate.equal) {
						next = append(next, candidate)
					}
				}
			}
		}
		if len(next) > ShellMaxBindingStates {
			return nil, errors.New("Too many possible shell variable bindings.")
		}
		result = append(result, variants)
		if !continuation {
			states = next
			previous = cmd.Separator
		}
	}
	return result, nil
}
