package grammar

import (
	"errors"
	"fmt"
	"maps"
	"regexp"
	"slices"
	"strings"

	"bbx-go/vocab"
)

func has(options map[string]any, flag string) bool {
	_, ok := options[flag]
	return ok
}

func nonempty(v any) bool {
	text, _ := v.(string)
	return strings.TrimSpace(text) != ""
}

// ValidateOptionRules checks flag presence and combinations before interpreting JSON.
// Both the MCP translator and the CLI call this with the original operand order.
func ValidateOptionRules(command string, options map[string]any, positionals []string) error {
	spec, ok := Lookup(command)
	if !ok {
		return fmt.Errorf("Unknown BBX subcommand: %s", command)
	}
	return spec.validate(options, positionals)
}

func (s SubcommandSpec) validate(options map[string]any, positionals []string) error {
	for _, opt := range s.Options {
		v, ok := options[opt.Flag]
		if opt.Required && !ok {
			return fmt.Errorf("%s requires %s", s.Name, opt.Flag)
		}
		if ok && len(opt.Choices) > 0 && !opt.accepts(v) {
			return fmt.Errorf("%s must be one of %s", opt.Flag, strings.Join(opt.Choices, ", "))
		}
	}
	for _, group := range s.groups() {
		flags := s.groupFlags(group)
		count := 0
		for _, flag := range flags {
			if has(options, flag) {
				count++
			}
		}
		if group == "prompt" && count != 1 {
			return fmt.Errorf("%s requires exactly one of %s", s.Name, strings.Join(flags, ", "))
		}
		if count > 1 {
			return fmt.Errorf("%s accepts at most one of %s", s.Name, strings.Join(flags, ", "))
		}
	}
	switch s.Name {
	case "branch":
		if !nonempty(options["--plan"]) && !nonempty(options["--goal"]) {
			return errors.New("branch requires --plan or --goal")
		}
	case "delegate":
		return s.validateDelegate(options)
	case "lead":
		if has(options, "--action") != has(options, "--conversation") || has(options, "--conversation") && !nonempty(options["--conversation"]) {
			return errors.New("lead requires --conversation and --action together for a continuation")
		}
	case "submit":
		return validateSubmit(options)
	case "abort":
		if !nonempty(options["--lease-id"]) {
			return errors.New("abort requires nonempty --lease-id")
		}
	case "status":
		return validateStatus(options, positionals)
	}
	return nil
}

func validateSubmit(options map[string]any) error {
	if !nonempty(options["--request-id"]) {
		return errors.New("submit requires nonempty --request-id")
	}
	if has(options, "--slices") || has(options, "--slices-file") {
		for _, flag := range []string{"--allow", "--context-refs", "--read-pins"} {
			if has(options, flag) {
				return fmt.Errorf("submit %s conflicts with --slices or --slices-file", flag)
			}
		}
	} else if has(options, "--intent") && !nonempty(options["--verify-cmd"]) {
		return errors.New("submit --intent requires --verify-cmd")
	}
	return nil
}

func validateStatus(options map[string]any, positionals []string) error {
	var operands [3]string
	if len(positionals) > len(operands) {
		return errors.New("status accepts at most repo, run_id, and slice_id")
	}
	copy(operands[:], positionals)
	repo, run, slice := operands[0], operands[1], operands[2]
	if slice != "" && run == "" {
		return errors.New("status slice_id requires run_id")
	}
	if run != "" && repo == "" {
		return errors.New("status run_id requires repo")
	}
	if has(options, "--branch") {
		if repo == "" {
			return errors.New("status --branch requires repo")
		}
		if run != "" || has(options, "--probe") || has(options, "--stats") {
			return errors.New("status --branch conflicts with run_id, --probe, or --stats")
		}
	}
	if has(options, "--history") && repo == "" && !has(options, "--stats") {
		return errors.New("status --history requires repo or --stats")
	}
	return nil
}

func (s SubcommandSpec) validateDelegate(options map[string]any) error {
	actions := DelegateOptions()
	// The caller has checked --action against the choices generated from this table.
	action := actions[slices.IndexFunc(actions, func(a DelegateAction) bool { return a.Name == options["--action"] })]
	for _, flag := range action.Required {
		if flag != "--allow" && !nonempty(options[flag]) {
			return fmt.Errorf("delegate %s requires nonempty %s", action.Name, flag)
		}
	}
	for _, opt := range s.Options {
		flag := opt.Flag
		if has(options, flag) && !opt.Required && !slices.Contains(action.Required, flag) && !slices.Contains(action.Optional, flag) {
			return fmt.Errorf("delegate %s does not accept %s", action.Name, flag)
		}
	}
	for _, flag := range slices.Sorted(maps.Keys(options)) {
		if _, known := s.option(flag); !known {
			return fmt.Errorf("delegate %s does not accept %s", action.Name, flag)
		}
	}
	if slices.Contains(action.Required, "--allow") {
		raw, provided := options["--allow"]
		if !provided {
			raw = []string{}
		}
		allow, err := ParseStringListOption("--allow", raw)
		if err != nil {
			return err
		}
		if len(allow) == 0 {
			return fmt.Errorf("delegate %s requires nonempty --allow", action.Name)
		}
	}
	branch, _ := options["--branch"].(string)
	deputy, _ := options["--deputy-id"].(string)
	return validateDelegationBranch(branch, action.Name, deputy)
}

func validateDelegationBranch(branch, action, deputy string) error {
	if !strings.HasPrefix(branch, "feat/") {
		return errors.New("delegate requires --branch feat/<slug>")
	}
	const sep = vocab.DelegationBranchSep
	parent := branch
	if action != "open" {
		i := strings.LastIndex(branch, sep)
		if i < 0 {
			return fmt.Errorf("delegate %s requires --branch feat/<slug>%s<id>", action, sep)
		}
		parent, deputy = branch[:i], branch[i+len(sep):]
	}
	if !regexp.MustCompile("^[A-Za-z0-9][A-Za-z0-9_-]*$").MatchString(deputy) || !vocab.IsOrdinaryBranch(deputy) {
		return errors.New("delegate requires a valid deputy slug")
	}
	_, parentErr := vocab.ParseOrdinaryBranchRef(parent, "cli")
	_, childErr := vocab.ParseBranchRef(parent+sep+deputy, false, "cli")
	if parentErr != nil || childErr != nil {
		return errors.New("Invalid delegation branch name")
	}
	return nil
}
