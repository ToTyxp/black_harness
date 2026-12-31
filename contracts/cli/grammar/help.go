package grammar

import (
	"fmt"
	"strings"
	"unicode/utf8"
)

const (
	defaultDescription = "Headless BBX V10 sandboxed worker & OCC runtime"
	helpWidth          = 78 // argparse's non-interactive 80-column terminal, less its margin.
	helpIndent         = 24
)

func commandNames() []string {
	var names []string
	for _, s := range Commands() {
		names = append(names, s.Name)
	}
	return names
}

func (opt OptionSpec) label() string {
	if !opt.TakesValue {
		return opt.Flag
	}
	metavar := strings.ToUpper(opt.Dest)
	if len(opt.Choices) > 0 {
		metavar = "{" + strings.Join(opt.Choices, ",") + "}"
	}
	return opt.Flag + " " + metavar
}

func (s SubcommandSpec) usageParts() (flags, positions []string) {
	flags = []string{"[-h]"}
	if s.Name == "" {
		return flags, []string{"{" + strings.Join(commandNames(), ",") + "} ..."}
	}
	for _, opt := range s.Options {
		label := opt.label()
		switch {
		case opt.MutexGroup != "":
			group := s.groupFlags(opt.MutexGroup)
			left, right := "[", "]"
			if opt.MutexGroup == "prompt" {
				left, right = "(", ")"
			}
			if group[0] == opt.Flag {
				label = left + label + " |"
			} else {
				label += right
			}
		case !opt.Required:
			label = "[" + label + "]"
		}
		flags = append(flags, label)
	}
	for _, p := range s.Operands() {
		name := p.Name
		if !p.Required {
			name = "[" + name + "]"
		}
		positions = append(positions, name)
	}
	return flags, positions
}

func (s SubcommandSpec) usage(prog string) string {
	flags, positions := s.usageParts()
	prefix := "usage: " + prog + " "
	flat := prefix + strings.Join(flags, " ") + " " + strings.Join(positions, " ")
	if utf8.RuneCountInString(flat) <= helpWidth {
		return flat + "\n"
	}
	indent := strings.Repeat(" ", utf8.RuneCountInString(prefix))
	lines := []string{}
	for _, parts := range [][]string{flags, positions} {
		line := prefix
		for i, part := range parts {
			if i > 0 {
				if utf8.RuneCountInString(line+" "+part) > helpWidth {
					lines = append(lines, line)
					line = indent
				} else {
					line += " "
				}
			}
			line += part
		}
		lines = append(lines, line)
		prefix = indent
	}
	return strings.Join(lines, "\n") + "\n"
}

func (s SubcommandSpec) help(prog, description string) string {
	var b strings.Builder
	b.WriteString(s.usage(prog))
	if s.Name == "" && description != "" {
		b.WriteString("\n" + description + "\n")
	}
	b.WriteString("\npositional arguments:\n")
	operands := s.Operands()
	if s.Name == "" {
		operands = []Positional{{Name: "{" + strings.Join(commandNames(), ",") + "}"}}
	}
	const help = "  -h, --help"
	width := len(help)
	for _, operand := range operands {
		width = max(width, len(operand.Name)+2)
		b.WriteString("  " + operand.Name + "\n")
	}
	for _, opt := range s.Options {
		width = max(width, len(opt.label())+2)
	}
	fmt.Fprintf(&b, "\noptions:\n%-*s%s\n", min(width+2, helpIndent), help, "show this help message and exit")
	for _, opt := range s.Options {
		b.WriteString("  " + opt.label() + "\n")
	}
	return b.String()
}
