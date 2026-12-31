package receipt

import (
	"cmp"
	"slices"
	"strings"

	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/textbudget"
)

// The first pass validates every selected value. All shorter frames consist
// exclusively of those values, UTF-8 previews, and codec-owned controls.
type encoder struct{ err error }

func (e *encoder) encode(value any) []byte {
	data, err := jsonstrict.MarshalWith(value, jsonstrict.Options{Separators: &[2]string{",", ":"}})
	if err != nil {
		e.err = err
	}
	return data
}

func (e *encoder) frame(data object) []byte {
	return append(e.encode(data), '\n')
}

func set(data *object, key string, value any) {
	for i, f := range *data {
		if f.Key == key {
			(*data)[i].Value = value
			return
		}
	}
	*data = append(*data, jsonstrict.Field{Key: key, Value: value})
}

func committed(data object) bool {
	return get(data, "ok") == true && (truthy(get(data, "landed_oid")) || truthy(get(data, "verified_sha")) || truthy(get(data, "parent_after")))
}

func (e *encoder) incomplete(data object, body string) []byte {
	failure := object{{Key: "ok", Value: committed(data)}, {Key: "truncated", Value: true}, {Key: "evidence_incomplete", Value: true}}
	for _, key := range strings.Fields("landed_oid verified_sha parent_after verdict intent_aligned reviewed_sha instance_id round contract_version base_ref base_sha preflight_event_id code exit_code phase lease_id run_id slice_id branch state generation delegation_id parent_instance_id child_instance_id session_id partial_output_bytes idle_for_sec out partial_out reason request_id omitted_fields") {
		if value := get(data, key); value != nil {
			candidate := append(failure, jsonstrict.Field{Key: key, Value: value})
			if len(e.frame(candidate)) <= MCPOutputLimitBytes {
				failure = candidate
			}
		}
	}
	if body != "" {
		failure = append(failure,
			jsonstrict.Field{Key: "hint", Value: "Use --out to save the complete exec output."},
			jsonstrict.Field{Key: "raw_preview", Value: textbudget.ClipUTF8(body, MCPPreviewBytes)})
		for len(e.frame(failure)) > MCPOutputLimitBytes {
			failure = failure[:len(failure)-1]
		}
	}
	return e.frame(failure)
}

// collection measures a repeated path in encoded bytes. When remove is true it
// edits the private projection, preserving each candidate's remaining fields.
func (e *encoder) collection(data any, path []string, remove bool) (any, int) {
	if path[0] == "*" {
		rows, _ := data.([]any)
		size := 0
		for i, row := range rows {
			next, n := e.collection(row, path[1:], remove)
			rows[i] = next
			size += n
		}
		return data, size
	}
	o, _ := data.(object)
	for i, f := range o {
		if f.Key != path[0] {
			continue
		}
		if len(path) > 1 {
			next, n := e.collection(f.Value, path[1:], remove)
			o[i].Value = next
			return data, n
		}
		values, ok := f.Value.([]any)
		if !ok || (len(values) == 0 && f.Key != "matched_paths") {
			break
		}
		if remove {
			return slices.Delete(o, i, i+1), 0
		}
		return data, len(e.encode(values))
	}
	return data, 0
}

func (e *encoder) reserveControls(data *object) []byte {
	frame := e.frame(*data)
	if len(frame) <= MCPOutputLimitBytes {
		return frame
	}
	type group struct {
		path string
		size int
	}
	var groups []group
	for _, path := range []string{
		"local_verify.matched_repo_paths", "join_verify.matched_repo_paths", "gate_result.matched_repo_paths",
		"failure_attribution.probe_failure.verify.matched_repo_paths",
		"violations", "conflict_markers", "whitespace_warnings", "child_attribution.candidates[*].matched_paths",
	} {
		_, size := e.collection(*data, collectionPath(path), false)
		if size > 0 {
			groups = append(groups, group{path, size})
		}
	}
	slices.SortStableFunc(groups, func(a, b group) int { return cmp.Compare(b.size, a.size) })
	var omitted []string
	for _, group := range groups {
		updated, _ := e.collection(*data, collectionPath(group.path), true)
		*data = updated.(object)
		omitted = append(omitted, group.path)
		set(data, "omitted_fields", omitted)
		frame = e.frame(*data)
		if len(frame) <= MCPOutputLimitBytes {
			break
		}
	}
	return frame
}

func collectionPath(path string) []string {
	return strings.Split(strings.ReplaceAll(path, "[*]", ".*"), ".")
}

func bodyKey(data object, command string) string {
	if command != "exec" || truthy(get(data, "out")) || truthy(get(data, "partial_out")) {
		return ""
	}
	if truthy(get(data, "raw_text")) {
		return "raw_text"
	}
	return "summary"
}

func (e *encoder) reduce(data object, command string) []byte {
	set(&data, "truncated", true)
	if get(data, "verdict") == "ISSUES_FOUND" || get(data, "intent_aligned") == false {
		set(&data, "ok", false)
		set(&data, "evidence_incomplete", true)
	}
	// Unsaved exec output either stays complete or becomes an explicit failure.
	body := bodyKey(data, command)
	var previews object
	for _, key := range []string{"error", "detail", "summary", "raw_text"} {
		if value, ok := get(data, key).(string); ok && key != body {
			previews = append(previews, jsonstrict.Field{Key: key, Value: value})
			set(&data, key, "")
		}
	}
	remaining := MCPOutputLimitBytes - len(e.reserveControls(&data))
	if remaining < 0 {
		text, _ := get(data, body).(string)
		return e.incomplete(data, text)
	}
	for _, entry := range previews {
		value := entry.Value.(string)
		preview := textbudget.ClipUTF8(value, MCPPreviewBytes)
		cost := len(e.encode(preview)) - 2
		if cost > remaining {
			// A control byte may require six bytes as a JSON escape.
			preview = textbudget.ClipUTF8(value, remaining/6)
			cost = len(e.encode(preview)) - 2
		}
		set(&data, entry.Key, preview)
		remaining -= cost
	}
	return e.frame(data)
}
