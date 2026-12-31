package grammar

import (
	"fmt"
	"path/filepath"
	"strings"
	"unicode"
	"unicode/utf8"

	"bbx-go/vocab"
)

// Namespace preserves argparse destination names. Values contains all defaults,
// including nil for omitted optional operands, but no executable handler.
type Namespace struct {
	Command string
	Values  map[string]any
}

// ParseError carries the process output. Code 0 is help on stdout, 2 is a
// syntax diagnostic on stderr. Parsing itself never exits the process.
type ParseError struct {
	Code int
	Text string
}

func (err *ParseError) Error() string { return err.Text }

func (s SubcommandSpec) failure(prog, msg string) error {
	return &ParseError{2, s.usage(prog) + prog + ": error: " + msg + "\n"}
}

func invalidChoice(name, arg string, choices []string) string {
	var options []string
	for _, v := range choices {
		options = append(options, vocab.QuoteDiagnostic(v))
	}
	return fmt.Sprintf("argument %s: invalid choice: %s (choose from %s)", name, vocab.QuoteDiagnostic(arg), strings.Join(options, ", "))
}

func negativeNumber(arg string) bool {
	rest := strings.TrimPrefix(arg, "-")
	r, _ := utf8.DecodeRuneInString(strings.TrimPrefix(rest, "."))
	return rest != arg && unicode.IsDigit(r)
}

func (s SubcommandSpec) optionLike(arg string) bool {
	if !strings.HasPrefix(arg, "-") || arg == "-" || negativeNumber(arg) {
		return false
	}
	// argparse treats an unknown option containing spaces as ordinary text.
	flag, _, _ := strings.Cut(arg, "=")
	_, known := s.option(flag)
	return known || helpFlag(flag) || strings.HasPrefix(arg, "-h") || !strings.Contains(arg, " ")
}

func (s SubcommandSpec) helpRequest(prog, description, flag, value string, explicit bool) error {
	if helpFlag(flag) && explicit {
		return s.failure(prog, "argument -h/--help: ignored explicit argument "+vocab.QuoteDiagnostic(value))
	}
	if helpFlag(flag) || strings.HasPrefix(flag, "-h") {
		return &ParseError{0, s.help(prog, description)}
	}
	return nil
}

// Parse takes the complete argv including its program name. The raw repository
// operand is left intact for status validation and lead's stable path identity.
func Parse(argv []string) (Namespace, error) {
	return ParseWithDescription(argv, defaultDescription)
}

func ParseWithDescription(argv []string, description string) (Namespace, error) {
	prog := "bbx"
	if len(argv) > 0 {
		prog = filepath.Base(argv[0])
		argv = argv[1:]
	}
	var top SubcommandSpec
	var unknown []string
	stopped := false
	for i, arg := range argv {
		if !stopped && arg == "--" {
			stopped = true
			continue
		}
		if !stopped && top.optionLike(arg) {
			flag, text, eq := strings.Cut(arg, "=")
			if err := top.helpRequest(prog, description, flag, text, eq); err != nil {
				return Namespace{}, err
			}
			unknown = append(unknown, arg)
			continue
		}
		spec, ok := Lookup(arg)
		if !ok {
			return Namespace{}, top.failure(prog, invalidChoice("command", arg, commandNames()))
		}
		return spec.parse(prog, argv[i+1:], unknown)
	}
	return Namespace{}, top.failure(prog, "the following arguments are required: command")
}

func (s SubcommandSpec) defaults() map[string]any {
	values := map[string]any{}
	for _, pos := range s.Operands() {
		values[pos.Name] = nil
	}
	for _, opt := range s.Options {
		switch {
		case opt.TakesValue:
			values[opt.Dest] = opt.Default
		case opt.MutexGroup == "multi_agent":
			values[opt.MutexGroup] = nil
		default:
			values[opt.Dest] = false
		}
	}
	return values
}

func (s SubcommandSpec) parse(program string, args, unknown []string) (Namespace, error) {
	prog := program + " " + s.Name
	values := s.defaults()
	operands := s.Operands()
	seen := map[string]string{}
	stopped := false
	pos := 0
	lastOperand := -1
	for i := 0; i < len(args); i++ {
		arg := args[i]
		if !stopped && arg == "--" {
			// A trailing separator belongs to the last positional only if adjacent.
			if pos == len(operands) && lastOperand != i-1 {
				unknown = append(unknown, arg)
			}
			stopped = true
			continue
		}
		if stopped || !s.optionLike(arg) {
			if pos < len(operands) {
				values[operands[pos].Name] = arg
				lastOperand = i
				pos++
			} else {
				unknown = append(unknown, arg)
			}
			continue
		}
		flag, text, eq := strings.Cut(arg, "=")
		if err := s.helpRequest(prog, "", flag, text, eq); err != nil {
			return Namespace{}, err
		}
		opt, ok := s.option(flag)
		if !ok {
			unknown = append(unknown, arg)
			continue
		}
		if opt.TakesValue && !eq {
			if i+1 == len(args) || s.optionLike(args[i+1]) {
				return Namespace{}, s.failure(prog, "argument "+flag+": expected one argument")
			}
			i++
			text = args[i]
		}
		if !opt.TakesValue && eq {
			return Namespace{}, s.failure(prog, "argument "+flag+": ignored explicit argument "+vocab.QuoteDiagnostic(text))
		}
		if !opt.accepts(text) {
			return Namespace{}, s.failure(prog, invalidChoice(flag, text, opt.Choices))
		}
		if group := opt.MutexGroup; group != "" {
			if prior := seen[group]; prior != "" && prior != flag {
				return Namespace{}, s.failure(prog, "argument "+flag+": not allowed with argument "+prior)
			}
			seen[group] = flag
		}
		switch {
		case opt.TakesValue:
			values[opt.Dest] = text
		case opt.MutexGroup == "multi_agent":
			values[opt.MutexGroup] = flag == "--multi-agent"
		default:
			values[opt.Dest] = true
		}
	}
	if message := s.missing(values, seen); message != "" {
		return Namespace{}, s.failure(prog, message)
	}
	if len(unknown) > 0 {
		return Namespace{}, SubcommandSpec{}.failure(program, "unrecognized arguments: "+strings.Join(unknown, " "))
	}
	return Namespace{s.Name, values}, nil
}

func (s SubcommandSpec) missing(values map[string]any, seen map[string]string) string {
	var required []string
	for _, pos := range s.Operands() {
		if pos.Required && values[pos.Name] == nil {
			required = append(required, pos.Name)
		}
	}
	for _, opt := range s.Options {
		if opt.Required && values[opt.Dest] == nil {
			required = append(required, opt.Flag)
		}
	}
	if len(required) > 0 {
		return "the following arguments are required: " + strings.Join(required, ", ")
	}
	for _, group := range s.groups() {
		if group == "prompt" && seen[group] == "" {
			return "one of the arguments " + strings.Join(s.groupFlags(group), " ") + " is required"
		}
	}
	return ""
}
