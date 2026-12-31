package mcp

import (
	"slices"
	"strings"
	"unicode"

	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/vocab"
)

type object = map[string]any

func stringList() object {
	return object{"type": "array", "items": object{"type": "string"}}
}

func sliceProperties(patch bool) object {
	required := grammar.ScopeKeys()
	verify := verifyDescription
	editText := "Include the full scope (allowed and protected) in the same patch. Changed edits require a new run."
	if !patch {
		required = []string{"allowed"}
		verify = "Omit to inherit top-level verify_cmd. " + verify
		editText = "Apply directly without a worker turn. Omit to request worker edits."
	}
	scope := object{}
	for _, key := range grammar.ScopeKeys() {
		scope[key] = stringList()
	}
	context := stringList()
	context["description"] = contextDescription
	props := object{
		"intent":       object{"type": "string", "description": "Omit by default when a single slice covers the task. Pass <=300 chars only to assign this slice's specific module boundary."},
		"scope":        object{"type": "object", "additionalProperties": false, "required": required, "properties": scope},
		"context_refs": context,
		"edits":        object{"type": "array", "minItems": 1, "items": batchedits.BatchEditItemSchema(false), "description": editText},
		"verify_cmd":   object{"type": "string", "description": verify},
		"effort":       object{"type": "string", "enum": modelpolicy.Default().Roles["worker"].AllowedEfforts},
	}
	if !patch {
		props["slice_id"] = object{"type": "string"}
		pins := stringList()
		pins["description"] = "Optional repository-relative file paths pinned by Git blob OID until wait absorption."
		props["read_pins"] = pins
	}
	return props
}

func optionKey(flag string) string {
	return strings.ReplaceAll(strings.TrimPrefix(flag, "--"), "-", "_")
}

// The numeric flags accept a literal CLI string or the indicated JSON number.
func numericKind(flag string) string {
	switch flag {
	case "--max-attempts", "--max-parallel", "--expect-round":
		return "integer"
	case "--deadline-ts", "--timeout-sec":
		return "number"
	}
	return ""
}

func optionSchema(opt grammar.OptionSpec) object {
	if !opt.TakesValue {
		return object{"type": "boolean"}
	}
	switch opt.Flag {
	case "--slices":
		item := object{"type": "object", "additionalProperties": false, "required": []string{"slice_id", "scope"}, "properties": sliceProperties(false)}
		return object{"type": "array", "items": item}
	case "--findings":
		fields := []string{"code", "summary", "action"}
		props := object{}
		for _, key := range fields {
			props[key] = object{"type": "string"}
		}
		return object{"type": "array", "items": object{"type": "object", "required": fields, "properties": props}}
	case "--patch":
		return object{"type": "object", "additionalProperties": false, "properties": sliceProperties(true)}
	}
	if slices.Contains(grammar.StringListOptions(), opt.Flag) {
		return stringList()
	}
	schema := object{"type": "string"}
	if kind := numericKind(opt.Flag); kind != "" {
		schema["type"] = []string{"string", kind}
	}
	if len(opt.Choices) > 0 {
		schema["enum"] = opt.Choices
	}
	if opt.Default != nil {
		schema["default"] = opt.Default
	}
	return schema
}

func delegationPattern() string {
	var pat strings.Builder
	for _, r := range vocab.DelegationBranchSep {
		if unicode.IsLetter(r) {
			pat.WriteString("[" + string(r) + string(unicode.ToUpper(r)) + "]")
		} else {
			pat.WriteRune(r)
		}
	}
	return pat.String()
}

func variants(required []string) []object {
	var choices []object
	for _, action := range grammar.DelegateOptions() {
		allowed := object{}
		for _, key := range required {
			allowed[key] = object{}
		}
		for _, flag := range slices.Concat(action.Required, action.Optional) {
			allowed[optionKey(flag)] = object{}
		}
		allowed["action"] = object{"enum": []string{action.Name}}
		if action.Name == "open" {
			allowed["branch"] = object{"not": object{"pattern": delegationPattern()}}
		}
		keys := []string{"action"}
		for _, flag := range action.Required {
			keys = append(keys, optionKey(flag))
		}
		choices = append(choices, object{"properties": allowed, "additionalProperties": false, "required": keys})
	}
	return choices
}

func inputSchema(spec grammar.SubcommandSpec, descriptions map[string]string) object {
	props := object{}
	required := []string{}
	for _, operand := range spec.Operands() {
		prop := object{"type": "string"}
		props[operand.Name] = prop
		if operand.Name == "repo" {
			desc := descriptions["repo"]
			if desc == "" {
				desc = "Absolute host repository path."
			}
			prop["description"] = desc
			if spec.MCPRepoDefault != "" {
				prop["default"] = spec.MCPRepoDefault
				continue
			}
		}
		if operand.Required {
			required = append(required, operand.Name)
		}
	}
	prompt := false
	for _, opt := range spec.Options {
		if opt.MutexGroup == "prompt" {
			prompt = true
		}
		if !opt.MCPExposed {
			continue
		}
		key := optionKey(opt.Flag)
		schema := optionSchema(opt)
		if desc := descriptions[key]; desc != "" {
			schema["description"] = desc
		}
		props[key] = schema
		if opt.Required {
			required = append(required, key)
		}
	}
	schema := object{"type": "object", "properties": props, "required": required, "additionalProperties": false}
	switch {
	case spec.Name == "branch":
		schema["allOf"] = []object{{"anyOf": []object{{"required": []string{"plan"}}, {"required": []string{"goal"}}}}}
	case spec.Name == "delegate":
		props["allow"].(object)["minItems"] = 1
		schema["allOf"] = []object{{"oneOf": variants(required)}}
	case prompt:
		schema["allOf"] = []object{{"oneOf": []object{{"required": []string{"prompt"}}, {"required": []string{"prompt_text"}}}}}
	}
	return schema
}

// ToolSchemas returns fresh host-visible definitions in the public tool order.
func ToolSchemas() []map[string]any {
	tools := toolDescriptions()
	options := optionDescriptions()
	var schemas []object
	for _, command := range ExposedSubcommands() {
		spec, _ := grammar.Lookup(command)
		schemas = append(schemas, object{"name": ToolName(command), "description": tools[command], "inputSchema": inputSchema(spec, options[command])})
	}
	return schemas
}
