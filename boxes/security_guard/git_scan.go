package securityguard

import "strings"

type GitOption struct {
	Index int
	Name  string
	Value *string
}

func (o GitOption) DisablesHooks() bool {
	return o.Name == "-c" && o.Value != nil && *o.Value == "core.hooksPath=/dev/null"
}

func (o GitOption) End() int {
	if o.Value != nil {
		return o.Index + 2
	}
	return o.Index + 1
}

// Directory distinguishes an empty -C argument from an unrelated flag.
func (o GitOption) Directory() *string {
	if o.Name == "-C" {
		return o.Value
	}
	return nil
}

func consumesGitValue(name string) bool {
	switch name {
	case "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix":
		return true
	}
	return false
}

func GitOptions(args []string) []GitOption {
	options := []GitOption{}
	for i := 0; i < len(args) && strings.HasPrefix(args[i], "-"); {
		opt := GitOption{Index: i, Name: args[i]}
		if consumesGitValue(opt.Name) {
			value := ""
			if i+1 < len(args) {
				value = args[i+1]
			}
			opt.Value = &value
		}
		options = append(options, opt)
		i = opt.End()
	}
	return options
}

// GitInvocation pads missing option values without altering the original command.
func GitInvocation(args []string) (subcommand string, tail, options []string) {
	end := 0
	for _, opt := range GitOptions(args) {
		end = opt.End()
	}
	if end < len(args) {
		return args[end], append([]string{}, args[end+1:]...), append([]string{}, args[:end]...)
	}
	options = append([]string{}, args...)
	if end > len(args) {
		options = append(options, "")
	}
	return "", []string{}, options
}

func needsGitDecision(option GitOption) bool {
	switch option.Name {
	case "--no-pager", "--literal-pathspecs", "--no-optional-locks":
		return false
	}
	return !option.DisablesHooks()
}

func GitOverrides(options []string) []GitOption {
	result := []GitOption{}
	for _, option := range GitOptions(options) {
		if needsGitDecision(option) {
			result = append(result, option)
		}
	}
	return result
}
