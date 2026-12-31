package cli

import (
	"io"
	"maps"
	"slices"
	"strings"
	"time"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func submitError(phase, code, detail string) error {
	err := vocab.NewError(phase, code, detail)
	err.ExitCode = 2
	return err
}

func listValues(args grammar.Namespace, key string) []any {
	entries, _ := args.Values[key].([]string)
	values := make([]any, len(entries))
	for i, s := range entries {
		values[i] = s
	}
	return values
}

func submitSlices(args grammar.Namespace, in io.Reader) ([]map[string]any, error) {
	raw := args.Values["slices"]
	file := OptionalText(args, "slices_file")
	if file == nil && raw == nil {
		if strings.TrimSpace(Text(args, "verify_cmd")) == "" {
			return nil, submitError("cli", "INVALID_ARGUMENTS", "Single-slice submit requires --verify-cmd")
		}
		allow := listValues(args, "allow")
		if len(allow) == 0 {
			return nil, submitError("cli", "INVALID_ARGUMENTS", "Single-slice submit requires nonempty --allow")
		}
		return []map[string]any{{
			"slice_id": "s1", "scope": map[string]any{"allowed": allow},
			"context_refs": listValues(args, "context_refs"), "read_pins": listValues(args, "read_pins"),
		}}, nil
	}
	var err error
	if file != nil {
		raw, err = ReadJSONFile(*file, "submit")
	} else if raw == "-" {
		raw, err = ReadStdinJSON(in, "submit")
	}
	if err != nil {
		return nil, err
	}
	array, ok := raw.([]any)
	if !ok {
		return nil, submitError("submit", "INVALID_SLICES", "Expected a JSON array of slices")
	}
	items := make([]map[string]any, len(array))
	for i, v := range array {
		row, ok := v.(map[string]any)
		if !ok {
			return nil, submitError("submit", "INVALID_SLICES", "Expected a JSON array of slices")
		}
		items[i] = maps.Clone(row)
	}
	return items, nil
}

func protectedScope(spec map[string]any, batch []any) (map[string]any, error) {
	scope := map[string]any{}
	if raw, ok := spec["scope"]; ok {
		scope, _ = raw.(map[string]any)
	}
	var paths []any
	valid := scope != nil
	if raw, ok := scope["protected"]; ok {
		paths, valid = raw.([]any)
	}
	seen := map[string]bool{}
	merged := make([]any, 0, len(paths)+len(batch))
	for _, raw := range slices.Concat(paths, batch) {
		path, ok := raw.(string)
		if !ok {
			valid = false
			break
		}
		if !seen[path] {
			merged = append(merged, path)
			seen[path] = true
		}
	}
	if !valid {
		return nil, vocab.NewError("spec", "BAD_SLICE_SPEC", "Expected a scope with a protected path array")
	}
	result := maps.Clone(scope)
	result["protected"] = merged
	return result, nil
}

type submitSources struct {
	plan, prior string
	session     *string
}

func sourcePointer(path string) *string {
	if path == "" {
		return nil
	}
	return &path
}

func batchSources(args grammar.Namespace) (submitSources, error) {
	var src submitSources
	var err error
	src.plan, err = SourceFile(args.Values["plan"], "--plan", "submit")
	if err != nil {
		return src, err
	}
	src.prior, err = SourceFile(args.Values["prior_review"], "--prior-review", "submit")
	if err != nil {
		return src, err
	}
	src.session, err = SessionFromPlan(sourcePointer(src.plan), OptionalText(args, "agy_session"))
	return src, err
}

func (src submitSources) apply(spec map[string]any) error {
	for _, field := range []struct{ key, flag, fallback string }{{"plan", "--plan", src.plan}, {"prior_review", "--prior-review", src.prior}} {
		if raw := spec[field.key]; raw != nil && raw != "" {
			path, err := SourceFile(raw, field.flag, "submit")
			if err != nil {
				return err
			}
			spec[field.key] = path
		} else if field.fallback != "" {
			spec[field.key] = field.fallback
		}
	}
	plan, _ := spec["plan"].(string)
	explicit := src.session
	override := spec["agy_session_dir"]
	if override != nil && override != "" {
		dir, ok := override.(string)
		if !ok {
			_, err := ResolveAGYSession(override)
			return err
		}
		explicit = &dir
	} else if plan == "" {
		return nil
	}
	session, err := SessionFromPlan(sourcePointer(plan), explicit)
	if err != nil {
		return err
	}
	if session != nil {
		spec["agy_session_dir"] = *session
	}
	return nil
}

func missingVerifier(command any) bool {
	text, isString := command.(string)
	return command == nil || isString && strings.TrimSpace(text) == ""
}

func prepareSlices(rt *container.RuntimeContainer, args grammar.Namespace, repo string, items []map[string]any, src submitSources) error {
	protected := listValues(args, "protect")
	wire := make([]any, len(items))
	for i, item := range items {
		wire[i] = item
	}
	if len(items) > 0 {
		if err := CheckHostPaths(rt, "submit", map[string]any{"slices": wire, "protect": protected}); err != nil {
			return err
		}
	}
	if err := CheckVerifiers(rt, "submit", repo, map[string]any{"verify_cmd": args.Values["verify_cmd"], "slices": wire}); err != nil {
		return err
	}
	for _, item := range items {
		spec := item
		if raw, exists := item["spec"]; exists {
			inner, ok := raw.(map[string]any)
			if !ok {
				continue
			}
			spec = maps.Clone(inner)
			item["spec"] = spec
		}
		scope, err := protectedScope(spec, protected)
		if err != nil {
			return err
		}
		spec["scope"] = scope
		if err := src.apply(spec); err != nil {
			return err
		}
		if _, has := spec["intent"]; !has && args.Values["intent"] != nil {
			spec["intent"] = args.Values["intent"]
		}
		if Text(args, "verify_cmd") == "" && missingVerifier(spec["verify_cmd"]) {
			if err := CheckVerifiers(rt, "submit", repo, map[string]any{"verify_cmd": ""}); err != nil {
				return err
			}
		}
	}
	return nil
}

func HandleSubmit(rt *container.RuntimeContainer, args grammar.Namespace, in io.Reader, launch func(*container.RuntimeContainer, string, worktree.SubmitResult) (string, error)) (map[string]any, int, error) {
	repo := Text(args, "repo")
	if err := CheckHostPaths(rt, "submit", map[string]any{"repo": repo, "plan": args.Values["plan"], "prior_review": args.Values["prior_review"], "slices_file": args.Values["slices_file"]}); err != nil {
		return nil, 0, err
	}
	src, err := batchSources(args)
	if err != nil {
		return nil, 0, err
	}
	items, err := submitSlices(args, in)
	if err != nil {
		return nil, 0, err
	}
	if err := prepareSlices(rt, args, repo, items, src); err != nil {
		return nil, 0, err
	}
	attempts, err := PositiveLimit(args.Values["max_attempts"], "--max-attempts")
	if err != nil {
		return nil, 0, err
	}
	started := time.Now()
	result, err := rt.OCC.Submit(repo, worktree.SubmitOptions{
		Branch: Text(args, "branch"), RequestID: Text(args, "request_id"), Slices: items,
		RunID: OptionalText(args, "run_id"), Model: OptionalText(args, "model"), Effort: OptionalText(args, "effort"),
		MaxAttempts: attempts, DefaultVerifyCmd: OptionalText(args, "verify_cmd"), AgySessionDir: src.session,
	})
	if err != nil {
		return nil, 0, err
	}
	warning, err := launch(rt, repo, result)
	if err != nil {
		return nil, 0, err
	}
	return submitReceipt(rt, args, result, warning, started)
}

func submitReceipt(rt *container.RuntimeContainer, args grammar.Namespace, result any, warning string, started time.Time) (map[string]any, int, error) {
	payload, err := AsDict(result)
	if err != nil {
		return nil, 0, err
	}
	if warning != "" {
		payload["job_host_diag_warning"] = warning
	}
	return leaseReceipt(rt, args, payload, started)
}
