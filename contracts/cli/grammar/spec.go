// Package grammar owns the public BBX CLI and its shared MCP option metadata.
package grammar

import (
	"slices"
	"strings"

	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/lead"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree/snapshot"
)

const ContractVersion = "16.0"

type OptionSpec struct {
	Flag, Dest           string
	TakesValue, Required bool
	Default              any
	FileOperand          bool
	MutexGroup           string
	Choices              []string
	MCPExposed           bool
}

type Positional struct {
	Name     string
	Required bool
}

type SubcommandSpec struct {
	Name           string
	Repo           bool
	Positionals    []Positional
	Options        []OptionSpec
	MCPRepoDefault string
}

func (s SubcommandSpec) Operands() []Positional {
	if s.Repo {
		return append([]Positional{{"repo", true}}, s.Positionals...)
	}
	return slices.Clone(s.Positionals)
}

type DelegateAction struct {
	Name               string
	Required, Optional []string
}

func DelegateOptions() []DelegateAction {
	return []DelegateAction{
		{"open", []string{"--deputy-id", "--allow", "--goal", "--gate"}, []string{"--read-pins", "--protect", "--max-attempts", "--max-parallel", "--deadline-ts", "--max-effort"}},
		{"shrink", []string{"--allow"}, nil},
		{"escalate", nil, []string{"--reason"}},
		{"takeover", []string{"--draft-sha"}, nil},
		{"abort", nil, []string{"--reason"}},
	}
}

func value(flag string) OptionSpec {
	return OptionSpec{Flag: flag, Dest: strings.ReplaceAll(flag[2:], "-", "_"), TakesValue: true, MCPExposed: true}
}

func required(opt OptionSpec) OptionSpec {
	opt.Required = true
	return opt
}

func file(flag string) OptionSpec {
	opt := value(flag)
	opt.FileOperand = true
	return opt
}

func toggle(flag string) OptionSpec {
	opt := value(flag)
	opt.TakesValue = false
	return opt
}

func choice(flag string, options ...string) OptionSpec {
	opt := value(flag)
	opt.Choices = slices.Clone(options)
	return opt
}

func exclusive(opt OptionSpec, group string, exposed bool) OptionSpec {
	opt.MutexGroup, opt.MCPExposed = group, exposed
	return opt
}

func withDefault(opt OptionSpec, fallback any) OptionSpec {
	opt.Default = fallback
	return opt
}

func optionalText(text *string) any {
	if text == nil {
		return nil
	}
	return *text
}

// Commands returns a fresh ordered grammar. A client cannot change another
// invocation's defaults, choices or permitted argument combinations.
func Commands() []SubcommandSpec {
	roles := modelpolicy.Default().Roles
	worker, review, execute := roles["worker"], roles["review"], roles[runner.ExecRole]
	var actions []string
	for _, action := range DelegateOptions() {
		actions = append(actions, action.Name)
	}
	branch := required(value("--branch"))
	maxEffort := func() OptionSpec { return choice("--max-effort", worker.AllowedEfforts...) }
	execEffort := func() OptionSpec {
		return withDefault(choice("--effort", execute.AllowedEfforts...), optionalText(execute.Effort))
	}
	prompt := exclusive(file("--prompt"), "prompt", true)
	text := exclusive(value("--prompt-text"), "prompt", true)
	continueTurn := toggle("--continue")
	continueTurn.Dest = "continue_turn"
	return []SubcommandSpec{
		{Name: "branch", Repo: true, Options: []OptionSpec{
			branch, choice("--coordinator", snapshot.BranchCoordinators()...), value("--base"), file("--plan"), value("--goal"),
			required(value("--gate")), value("--protect"), value("--agy-session"), value("--frozen-model"), maxEffort(),
			value("--max-attempts"), value("--max-parallel"), value("--deadline-ts"), toggle("--reset"),
		}},
		{Name: "delegate", Repo: true, Options: []OptionSpec{
			required(choice("--action", actions...)), branch, value("--deputy-id"), value("--allow"), value("--read-pins"),
			value("--protect"), value("--goal"), value("--gate"), value("--max-attempts"), value("--max-parallel"),
			value("--deadline-ts"), maxEffort(), value("--draft-sha"), value("--reason"),
		}},
		{Name: "lead", Repo: true, Options: []OptionSpec{
			branch, required(choice("--tier", lead.LeadTiers()...)), value("--conversation"), choice("--action", lead.RelayResumeActions()...),
		}},
		{Name: "submit", Repo: true, Options: []OptionSpec{
			branch, required(value("--request-id")), value("--intent"), exclusive(value("--slices"), "submit_mode", true),
			exclusive(file("--slices-file"), "submit_mode", false), value("--verify-cmd"), value("--allow"), value("--read-pins"),
			value("--protect"), value("--context-refs"), file("--plan"), file("--prior-review"), value("--agy-session"),
			value("--model"), choice("--effort", worker.AllowedEfforts...), value("--max-attempts"), value("--run-id"),
		}},
		{Name: "wait", Repo: true, Options: []OptionSpec{branch, value("--lease-ids"), value("--timeout-sec")}},
		{Name: "abort", Repo: true, Options: []OptionSpec{branch, required(value("--lease-id")), withDefault(value("--reason"), "")}},
		{Name: "review", Repo: true, Options: []OptionSpec{
			branch, value("--focus"), exclusive(toggle("--multi-agent"), "multi_agent", true), exclusive(toggle("--no-multi-agent"), "multi_agent", false),
			value("--gate"), file("--plan"), file("--prior-review"), value("--protect"), file("--out"), value("--agy-session"),
			withDefault(choice("--effort", review.AllowedEfforts...), optionalText(review.Effort)), withDefault(value("--model"), optionalText(review.Model)),
		}},
		{Name: "exec", Repo: true, Options: []OptionSpec{
			prompt, text, file("--instructions"), file("--schema"), file("--out"), withDefault(choice("--sandbox", guardpolicy.ValidSandboxModes()...), runner.DefaultExecSandbox),
			execEffort(), withDefault(value("--model"), optionalText(execute.Model)), value("--session"), value("--agy-session"), toggle("--multi-agent"),
		}},
		{Name: "consult", Repo: true, MCPRepoDefault: ".", Options: []OptionSpec{prompt, text, execEffort(), toggle("--multi-agent")}},
		{Name: "merge-main", Repo: true, Positionals: []Positional{{"branch", true}, {"verified_sha", true}}, Options: []OptionSpec{toggle("--cleanup")}},
		{Name: "merge-branch", Repo: true, Positionals: []Positional{{"branch", true}, {"verified_sha", true}}, Options: []OptionSpec{toggle("--cleanup")}},
		{Name: "status", Positionals: []Positional{{"repo", false}, {"run_id", false}, {"slice_id", false}},
			Options: []OptionSpec{toggle("--pool"), toggle("--probe"), toggle("--stats"), value("--branch"), toggle("--history")}},
		{Name: "run", Repo: true, Positionals: []Positional{{"run_id", true}, {"slice_id", true}}, Options: []OptionSpec{
			value("--model"), choice("--effort", worker.AllowedEfforts...), toggle("--auto-stage"), continueTurn, withDefault(value("--note"), ""),
			value("--findings"), value("--expect-round"), value("--max-attempts"), toggle("--fresh-session"), toggle("--rebase-target"),
		}},
		{Name: "reverify", Repo: true, Positionals: []Positional{{"run_id", true}, {"slice_id", true}},
			Options: []OptionSpec{toggle("--auto-stage"), value("--expect-round"), withDefault(value("--note"), "")}},
		{Name: "update-spec", Repo: true, Positionals: []Positional{{"run_id", true}, {"slice_id", true}}, Options: []OptionSpec{required(value("--patch"))}},
		{Name: "recast", Repo: true, Positionals: []Positional{{"run_id", true}, {"slice_id", true}}, Options: []OptionSpec{withDefault(value("--reason"), "")}},
		{Name: "land-batch", Repo: true, Positionals: []Positional{{"run_id", true}}, Options: []OptionSpec{toggle("--handoff")}},
		{Name: "gc", Repo: true, Options: []OptionSpec{toggle("--apply")}},
	}
}

func Lookup(command string) (SubcommandSpec, bool) {
	for _, spec := range Commands() {
		if spec.Name == command {
			return spec, true
		}
	}
	return SubcommandSpec{}, false
}

func IsHelp(argv []string) bool {
	if len(argv) < 2 || len(argv) > 3 || !helpFlag(argv[len(argv)-1]) {
		return false
	}
	if len(argv) == 2 {
		return true
	}
	_, known := Lookup(argv[1])
	return known
}

func helpFlag(flag string) bool { return flag == "-h" || flag == "--help" }

func (s SubcommandSpec) option(flag string) (OptionSpec, bool) {
	for _, opt := range s.Options {
		if opt.Flag == flag {
			return opt, true
		}
	}
	return OptionSpec{}, false
}

func (s SubcommandSpec) groups() []string {
	var groups []string
	for _, opt := range s.Options {
		if opt.MutexGroup != "" && !slices.Contains(groups, opt.MutexGroup) {
			groups = append(groups, opt.MutexGroup)
		}
	}
	return groups
}

func (s SubcommandSpec) groupFlags(group string) []string {
	var flags []string
	for _, opt := range s.Options {
		if opt.MutexGroup == group {
			flags = append(flags, opt.Flag)
		}
	}
	return flags
}

func (opt OptionSpec) accepts(raw any) bool {
	text, ok := raw.(string)
	return ok && (len(opt.Choices) == 0 || slices.Contains(opt.Choices, text))
}
