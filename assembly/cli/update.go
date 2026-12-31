package cli

import (
	"io"
	"maps"
	"strings"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
)

func updatePatch(raw any, in io.Reader) (map[string]any, error) {
	if raw == "-" {
		value, err := ReadStdinJSON(in, "update-spec")
		if err != nil {
			return nil, err
		}
		if err := grammar.ValidateDecodedOptions("update-spec", map[string]any{"--patch": value}, nil); err != nil {
			return nil, sliceArgumentError("INVALID_ARGUMENTS", err.Error())
		}
		raw = value
	}
	return maps.Clone(raw.(map[string]any)), nil
}

func resolvePatchPaths(patch map[string]any) error {
	for _, key := range []string{"plan", "prior_review"} {
		if raw, _ := patch[key].(string); raw != "" {
			path, err := SourceFile(raw, "--"+strings.ReplaceAll(key, "_", "-"), "update-spec")
			if err != nil {
				return err
			}
			patch[key] = path
		}
	}
	if raw, _ := patch["agy_session_dir"].(string); raw != "" {
		session, err := ResolveAGYSession(raw)
		if err != nil {
			return err
		}
		patch["agy_session_dir"] = *session
	}
	return nil
}

func successfulSliceChange(result map[string]any, err error) (map[string]any, int, error) {
	if err != nil {
		return nil, 0, err
	}
	response := map[string]any{"ok": true}
	maps.Copy(response, result)
	return response, 0, nil
}

// HandleUpdateSpec checks the caller's original operands before resolving
// source files. A plan and prior review remain paths, never inline text.
func HandleUpdateSpec(rt *container.RuntimeContainer, args grammar.Namespace, in io.Reader) (map[string]any, int, error) {
	patch, err := updatePatch(args.Values["patch"], in)
	if err != nil {
		return nil, 0, err
	}
	repo := Text(args, "repo")
	if err := CheckHostPaths(rt, "update-spec", map[string]any{"repo": repo, "patch": patch}); err != nil {
		return nil, 0, err
	}
	if err := CheckVerifiers(rt, "update-spec", repo, map[string]any{"patch": patch}); err != nil {
		return nil, 0, err
	}
	if err := resolvePatchPaths(patch); err != nil {
		return nil, 0, err
	}
	return successfulSliceChange(rt.OCC.UpdateSpec(repo, Text(args, "run_id"), Text(args, "slice_id"), patch))
}

func HandleRecast(rt *container.RuntimeContainer, args grammar.Namespace) (map[string]any, int, error) {
	return successfulSliceChange(rt.OCC.RecastSlice(Text(args, "repo"), Text(args, "run_id"), Text(args, "slice_id"), Text(args, "reason")))
}
