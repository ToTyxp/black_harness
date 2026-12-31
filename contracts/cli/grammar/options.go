package grammar

import (
	"fmt"
	"maps"
	"strings"

	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/runtimeenv"
)

// ParseSubcommandArgs is the non-executing token parser used by the guard.
// It does not enforce operand counts or required options. Call ValidateOptions
// on the supplied flags for semantic checks. A nil map denotes invalid tokens.
func ParseSubcommandArgs(command string, args []string) (map[string]string, []string) {
	spec, ok := Lookup(command)
	if !ok {
		return nil, []string{}
	}
	flags := map[string]string{}
	operands := []string{}
	for i := 0; i < len(args); i++ {
		arg := args[i]
		if arg == "--" {
			operands = append(operands, args[i+1:]...)
			break
		}
		if !strings.HasPrefix(arg, "-") || arg == "-" || negativeNumber(arg) {
			operands = append(operands, arg)
			continue
		}
		flag, text, eq := strings.Cut(arg, "=")
		opt, found := spec.option(flag)
		if !found || !opt.TakesValue && eq {
			return nil, []string{}
		}
		if opt.TakesValue && !eq {
			i++
			if i == len(args) || strings.HasPrefix(args[i], "--") && !strings.Contains(args[i], " ") {
				return nil, []string{}
			}
			text = args[i]
		}
		if !opt.accepts(text) {
			return nil, []string{}
		}
		flags[flag] = text
	}
	for _, flag := range StringListOptions() {
		if text, ok := flags[flag]; ok {
			items, err := ParseStringListOption(flag, text)
			if err != nil {
				return nil, []string{}
			}
			data, err := jsonstrict.Marshal(items)
			if err != nil {
				return nil, []string{}
			}
			flags[flag] = string(data)
		}
	}
	return flags, operands
}

// DecodeNamespace checks the original operands before path normalization. Structured
// options are decoded once; findings remain text for the worktree port.
func DecodeNamespace(parsed Namespace) (Namespace, error) {
	spec, ok := Lookup(parsed.Command)
	if !ok {
		return Namespace{}, fmt.Errorf("Unknown BBX subcommand: %s", parsed.Command)
	}
	options := map[string]any{}
	for _, opt := range spec.Options {
		val := parsed.Values[opt.Dest]
		if val != nil && (opt.TakesValue || val == true) {
			options[opt.Flag] = val
		}
	}
	var operands []string
	for _, pos := range spec.Operands() {
		text, _ := parsed.Values[pos.Name].(string)
		operands = append(operands, text)
	}
	if err := spec.validate(options, operands); err != nil {
		return Namespace{}, err
	}
	values := maps.Clone(parsed.Values)
	for _, flag := range JSONOptionNames() {
		if raw, ok := options[flag]; ok {
			decoded, err := decodeJSONOption(flag, raw)
			if err != nil {
				return Namespace{}, err
			}
			if flag != "--findings" {
				opt, _ := spec.option(flag)
				values[opt.Dest] = decoded
			}
		}
	}
	if repo, ok := values["repo"].(string); ok {
		if spec.Name == "lead" {
			repo = runtimeenv.ResolvePath(runtimeenv.ExpandHostPath(repo, nil, ""))
			values["lead_repo"] = repo
		}
		values["repo"] = runtimeenv.ResolveCanonicalPath(repo)
	}
	return Namespace{parsed.Command, values}, nil
}
