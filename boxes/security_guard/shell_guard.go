// Package securityguard inspects host requests without executing their contents.
package securityguard

import (
	"regexp"
	"slices"
	"strings"
	"unicode"
	"unicode/utf8"
)

type ShellWord struct {
	Raw, Operator string
}

func (w ShellWord) Heredoc() bool {
	op := strings.TrimLeft(w.Operator, "0123456789")
	return op == "<<" || op == "<<-"
}

type ShellCommand struct {
	Words         []string
	Redirects     [][2]string
	Assignments   int
	Literal       bool
	Separator     string
	Tokens        []ShellWord
	Span          [2]int // Code point offsets in the original command.
	SyntaxOK      bool   `json:"syntax_ok"`
	HeredocQuoted bool   `json:"heredoc_quoted"`
}

const (
	singleQuoted = `'[^']*'`
	doubleQuoted = `"(?:\\(?s:.)|[^"\\])*"`
	quotedWord   = singleQuoted + "|" + doubleQuoted
	escapedRune  = `\\(?s:.)`
	backtickWord = `\x60[^\x60]*\x60`
)

var (
	shellToken = regexp.MustCompile(`^(?:(&>>?|\p{Nd}*(?:<<<|<<-?|<>|>>|>\||[<>]&|[<>]))|(&&|\|\||[;&|()\n])|((?:` +
		quotedWord + "|" + backtickWord + "|" + escapedRune + `|[^\s\v\pZ\x{85}\x{1c}-\x{1f};|&<>()'"\x60\\])+)|(?s:.))`)
	shellPart       = regexp.MustCompile(quotedWord + "|" + escapedRune + `|[^'"\\]`)
	activeCharacter = regexp.MustCompile(`(?:^|[^\\])(?:\\\\)*[$\x60]`)
	doubleEscape    = regexp.MustCompile(`\\["\\$\x60\n]`)
	assignment      = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*=`)
	shellEval       = regexp.MustCompile(`^-[eluvx]*c$`)
)

func IsShell(name string) bool     { return name == "sh" || name == "bash" || name == "zsh" }
func IsShellEval(flag string) bool { return shellEval.MatchString(flag) }

func decodeWord(raw, home string, delimiter bool) (string, bool) {
	var word strings.Builder
	literal := true
	for _, piece := range shellPart.FindAllString(raw, -1) {
		switch piece[0] {
		case '\'':
			word.WriteString(piece[1 : len(piece)-1])
		case '"':
			literal = literal && !activeCharacter.MatchString(piece)
			word.WriteString(doubleEscape.ReplaceAllStringFunc(piece[1:len(piece)-1], unescape))
		case '\\':
			word.WriteString(unescape(piece))
		default:
			word.WriteString(piece)
			literal = literal && !strings.Contains("$\x60*?[]{}!", piece)
		}
	}
	value := word.String()
	if delimiter {
		return value, true
	}
	if raw == "~" || strings.HasPrefix(raw, "~/") {
		value = home + value[1:]
	} else if strings.HasPrefix(raw, "~") || strings.HasPrefix(raw, "=") {
		literal = false
	}
	return value, literal
}

func unescape(piece string) string { return strings.TrimSuffix(piece[1:], "\n") }

func DecodeCommand(tokens []ShellWord, home, separator string, span [2]int, syntaxOK bool) ShellCommand {
	cmd := ShellCommand{
		Words: []string{}, Redirects: [][2]string{}, Literal: syntaxOK,
		Separator: separator, Tokens: slices.Clone(tokens), Span: span, SyntaxOK: syntaxOK,
	}
	for _, token := range tokens {
		value, literal := decodeWord(token.Raw, home, token.Heredoc())
		cmd.Literal = cmd.Literal && literal
		if token.Operator != "" {
			cmd.Redirects = append(cmd.Redirects, [2]string{token.Operator, value})
		} else {
			if len(cmd.Words) == cmd.Assignments && isAssignment(token.Raw) {
				cmd.Assignments++
			}
			cmd.Words = append(cmd.Words, value)
		}
	}
	return cmd
}

func isAssignment(raw string) bool {
	return assignment.MatchString(strings.ReplaceAll(raw, "\\\n", ""))
}

func startsComment(src string, offset int) bool {
	if src[offset] != '#' {
		return false
	}
	prev, _ := utf8.DecodeLastRuneInString(src[:offset])
	return offset == 0 || unicode.IsSpace(prev) || prev >= '\x1c' && prev <= '\x1f' || strings.ContainsRune(";&|()", prev)
}

func consumeHeredoc(src string, offset int, doc ShellWord, cmd *ShellCommand) int {
	delimiter, _ := decodeWord(doc.Raw, "", true)
	quoted := strings.ContainsAny(strings.ReplaceAll(doc.Raw, "\\\n", ""), "'\"\\")
	closed := false
	for offset < len(src) {
		line, rest, _ := strings.Cut(src[offset:], "\n")
		offset = len(src) - len(rest)
		if strings.HasSuffix(doc.Operator, "-") {
			line = strings.TrimLeft(line, "\t")
		}
		if line == delimiter {
			closed = true
			break
		}
	}
	ok := cmd.SyntaxOK && quoted && closed
	cmd.Literal = cmd.Literal && ok
	cmd.SyntaxOK = ok
	cmd.HeredocQuoted = ok
	return offset
}

// SplitCommands keeps the original quoting, command boundaries and redirect
// order. A here-document starts at the next newline, after any other commands.
func SplitCommands(src, home string) []ShellCommand {
	type document struct {
		index int
		token ShellWord
	}
	var docs []document
	var commands []ShellCommand
	tokens := []ShellWord{}
	start, offset, runeStart := 0, 0, 0
	pending := ""
	valid := true
	for {
		offset += len(src[offset:]) - len(strings.TrimLeft(src[offset:], " \t"))
		if offset < len(src) && startsComment(src, offset) {
			line, _, _ := strings.Cut(src[offset:], "\n")
			offset += len(line)
		}
		part := shellToken.FindStringSubmatch(src[offset:])
		if part == nil || part[2] != "" {
			separator := ""
			if part != nil {
				separator = part[2]
			}
			span := [2]int{runeStart, runeStart + utf8.RuneCountInString(src[start:offset])}
			commands = append(commands, DecodeCommand(tokens, home, separator, span, valid && pending == ""))
			end := offset
			offset += len(separator)
			if separator == "\n" || separator == "" {
				for _, doc := range docs {
					offset = consumeHeredoc(src, offset, doc.token, &commands[doc.index])
				}
				docs = nil
			}
			if separator == "" {
				return commands
			}
			runeStart = span[1] + utf8.RuneCountInString(src[end:offset])
			start = offset
			tokens, pending, valid = []ShellWord{}, "", true
			continue
		}
		offset += len(part[0])
		switch {
		case part[1] != "":
			valid = valid && pending == ""
			pending = part[1]
		case part[3] != "":
			if part[3] == "\\\n" {
				continue
			}
			word := ShellWord{part[3], pending}
			tokens = append(tokens, word)
			if word.Heredoc() {
				docs = append(docs, document{len(commands), word})
			}
			pending = ""
		default:
			valid = false
		}
	}
}

func isWrapper(program string) bool {
	return program == "env" || program == "command" || program == "exec" || program == "time" || program == "nohup"
}

// VisibleExecution unwraps command prefixes. It reports directory changes
// separately so the caller can check each directory against the same policy.
func VisibleExecution(segment ShellCommand) (words, directories []string) {
	words = segment.Words[segment.Assignments:]
	directories = []string{}
	for len(words) > 0 {
		program := words[0][strings.LastIndexByte(words[0], '/')+1:]
		if !isWrapper(program) {
			break
		}
		words = words[1:]
		for len(words) > 0 && strings.HasPrefix(words[0], "-") {
			flag := words[0]
			words = words[1:]
			if flag == "--" {
				break
			}
			if program == "env" {
				switch {
				case (flag == "-u" || flag == "--unset") && len(words) > 0:
					words = words[1:]
				case (flag == "-C" || flag == "--chdir") && len(words) > 0:
					directories = append(directories, words[0])
					words = words[1:]
				case strings.HasPrefix(flag, "--chdir="):
					directories = append(directories, strings.TrimPrefix(flag, "--chdir="))
				}
			}
			if program == "command" && (flag == "-v" || flag == "-V") {
				return []string{}, directories
			}
		}
		if program == "env" {
			for len(words) > 0 && assignment.MatchString(words[0]) {
				words = words[1:]
			}
		}
	}
	return slices.Clone(words), directories
}
