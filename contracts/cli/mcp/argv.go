package mcp

import (
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"slices"
	"strconv"
	"strings"

	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/primitives/jsonstrict"
)

const defaultStdinThresholdBytes = 64 * 1024

func unknownFields(args, allowed object) []string {
	var unknown []string
	for key := range args {
		if _, ok := allowed[key]; !ok {
			unknown = append(unknown, key)
		}
	}
	slices.Sort(unknown)
	return unknown
}

func validScope(raw any, required []string) bool {
	scope, ok := raw.(object)
	if !ok {
		return false
	}
	for _, name := range required {
		if _, ok := scope[name]; !ok {
			return false
		}
	}
	for name, value := range scope {
		paths, ok := value.([]any)
		if !ok || !slices.Contains(grammar.ScopeKeys(), name) {
			return false
		}
		for _, path := range paths {
			if _, ok := path.(string); !ok {
				return false
			}
		}
	}
	return true
}

func validateSlice(flag string, item object, props object) error {
	_, hasID := item["slice_id"]
	_, hasScope := item["scope"]
	if flag == "--slices" && (!hasID || !hasScope) {
		return fmt.Errorf("%s requires slice_id and scope", flag)
	}
	if unknown := unknownFields(item, props); len(unknown) > 0 {
		return fmt.Errorf("%s contains unknown fields: %s", flag, strings.Join(unknown, ", "))
	}
	// A decoded Go map has no insertion order. Use a stable field order for diagnostics.
	for _, key := range slices.Sorted(maps.Keys(item)) {
		raw := item[key]
		schema := props[key].(object)
		switch key {
		case "scope":
			if !validScope(raw, schema["required"].([]string)) {
				return fmt.Errorf("%s has invalid scope", flag)
			}
		case "edits", "context_refs":
			// Already checked by the common decoded CLI validator.
			continue
		case "read_pins":
			if _, ok := raw.([]any); !ok {
				raw = nil
			}
			if _, err := grammar.ParseStringListOption(flag+"."+key, raw); err != nil {
				return err
			}
		default:
			text, ok := raw.(string)
			choices, _ := schema["enum"].([]string)
			if !ok || len(choices) > 0 && !slices.Contains(choices, text) {
				return fmt.Errorf("%s.%s requires a valid string", flag, key)
			}
		}
	}
	return nil
}

func encodeJSON(flag string, value any) (string, error) {
	if err := grammar.ValidateJSONOption(flag, value); err != nil {
		return "", err
	}
	switch flag {
	case "--slices":
		props := sliceProperties(false)
		for _, item := range value.([]any) {
			if err := validateSlice(flag, item.(object), props); err != nil {
				return "", err
			}
		}
	case "--patch":
		if err := validateSlice(flag, value.(object), sliceProperties(true)); err != nil {
			return "", err
		}
	}
	raw, err := jsonstrict.MarshalWith(value, jsonstrict.Options{EnsureASCII: false})
	if err != nil {
		return "", fmt.Errorf("%s requires a JSON value", flag)
	}
	return string(raw), nil
}

func numericOperand(kind string, value any) bool {
	switch n := value.(type) {
	case int:
		return kind != ""
	case json.Number:
		return kind == "number" || kind == "integer" && !strings.ContainsAny(string(n), ".Ee")
	case float64:
		return kind == "number"
	}
	return false
}

// jsonstrict preserves out-of-range machine integers as json.Number. Only
// number options must survive the reference bridge’s float finiteness test.
func integerOverflowsFloat(kind string, value any) bool {
	n, ok := value.(json.Number)
	if !ok || kind != "number" || strings.ContainsAny(string(n), ".Ee") {
		return false
	}
	_, err := n.Float64()
	return errors.Is(err, strconv.ErrRange)
}

func encodeOption(opt grammar.OptionSpec, value any) (string, error) {
	if slices.Contains(grammar.JSONOptionNames(), opt.Flag) {
		return encodeJSON(opt.Flag, value)
	}
	if opt.FileOperand {
		if err := requireHostPath(opt.Flag, value); err != nil {
			return "", err
		}
	}
	if text, ok := value.(string); ok {
		return text, nil
	}
	kind := numericKind(opt.Flag)
	if integerOverflowsFloat(kind, value) {
		return "", fmt.Errorf("int too large to convert to float")
	}
	if numericOperand(kind, value) {
		if encoded, err := jsonstrict.Marshal(value); err == nil {
			return string(encoded), nil
		}
	}
	return "", fmt.Errorf("%s requires a string value", opt.Flag)
}

func positionals(spec grammar.SubcommandSpec, args object) ([]string, error) {
	var values []string
	for _, operand := range spec.Operands() {
		name := operand.Name
		value, present := args[name]
		def := ""
		if name == "repo" {
			def = spec.MCPRepoDefault
		}
		if !present {
			if def == "" {
				if operand.Required {
					return nil, fmt.Errorf("%s requires %s", spec.Name, name)
				}
				values = append(values, "")
				continue
			}
			value = def
		}
		if name == "repo" && (def == "" || value != def) {
			if err := requireHostPath(name, value); err != nil {
				return nil, err
			}
		}
		text, ok := value.(string)
		if !ok || text == "" {
			return nil, fmt.Errorf("%s requires a nonempty string", name)
		}
		values = append(values, text)
	}
	return values, nil
}

func useStdin(flag, encoded string, limit *int) bool {
	switch flag {
	case "--patch", "--slices", "--prompt-text":
		if limit != nil {
			return encoded == "-" || len(encoded) > *limit
		}
		return flag == "--patch" || encoded == "-" || len(encoded) > defaultStdinThresholdBytes
	}
	return false
}

func encodeOptions(spec grammar.SubcommandSpec, args object, limit *int) (object, *string, error) {
	options := object{}
	var payload *string
	for _, opt := range spec.Options {
		value, present := args[optionKey(opt.Flag)]
		if !opt.MCPExposed || !present {
			continue
		}
		if !opt.TakesValue {
			enabled, ok := value.(bool)
			if !ok {
				return nil, nil, fmt.Errorf("%s requires a boolean", opt.Flag)
			}
			if enabled {
				options[opt.Flag] = ""
			} else if opt.MutexGroup == "multi_agent" {
				options["--no-multi-agent"] = ""
			}
			continue
		}
		if list, ok := value.([]any); opt.Flag == "--findings" && ok && len(list) == 0 {
			continue
		}
		encoded, err := encodeOption(opt, value)
		if err != nil {
			return nil, nil, err
		}
		if useStdin(opt.Flag, encoded, limit) {
			payload = &encoded
			options[opt.Flag] = "-"
		} else {
			options[opt.Flag] = encoded
		}
	}
	return options, payload, nil
}

func validateKeys(spec grammar.SubcommandSpec, args object) error {
	fields := object{}
	for _, o := range spec.Options {
		if o.MCPExposed {
			fields[optionKey(o.Flag)] = nil
		}
	}
	for _, p := range spec.Operands() {
		fields[p.Name] = nil
	}
	if unknown := unknownFields(args, fields); len(unknown) > 0 {
		return fmt.Errorf("Unknown %s MCP arguments: %s", spec.Name, strings.Join(unknown, ", "))
	}
	return nil
}

func render(spec grammar.SubcommandSpec, options object, values []string) []string {
	argv := []string{spec.Name}
	for _, opt := range spec.Options {
		if value, ok := options[opt.Flag]; ok {
			arg := opt.Flag
			if opt.TakesValue {
				arg += "=" + value.(string)
			}
			argv = append(argv, arg)
		}
	}
	for len(values) > 0 && values[len(values)-1] == "" {
		values = values[:len(values)-1]
	}
	if len(values) > 0 {
		argv = append(argv, "--")
		argv = append(argv, values...)
	}
	return argv
}

// ArgsToCLI consumes the JSON types returned by jsonstrict.Load. A nil limit
// always sends patches over stdin. Other large values use their UTF-8 size.
func ArgsToCLI(command string, arguments map[string]any, stdinThresholdBytes *int) ([]string, *string, error) {
	if !slices.Contains(ExposedSubcommands(), command) {
		return nil, nil, fmt.Errorf("Unknown BBX MCP subcommand: %s", command)
	}
	args, err := stripMeta(arguments)
	if err != nil {
		return nil, nil, err
	}
	spec, _ := grammar.Lookup(command)
	if err := validateKeys(spec, args); err != nil {
		return nil, nil, err
	}
	values, err := positionals(spec, args)
	if err != nil {
		return nil, nil, err
	}
	options, payload, err := encodeOptions(spec, args, stdinThresholdBytes)
	if err != nil {
		return nil, nil, err
	}
	if err := grammar.ValidateOptionRules(command, options, values); err != nil {
		return nil, nil, err
	}
	for _, flag := range grammar.StringListOptions() {
		if _, ok := options[flag]; ok {
			if err := grammar.ValidateStringList(flag, args[optionKey(flag)]); err != nil {
				return nil, nil, err
			}
		}
	}
	return render(spec, options, values), payload, nil
}
