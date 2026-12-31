package receipt

import (
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"slices"
	"strings"

	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/textbudget"
)

type object = jsonstrict.Object

// EncodeCLIReceipt emits a single compact UTF-8 frame, including the final LF.
// A typed record uses its exported JSON field names. A map has no insertion
// order; callers with ordered input can instead pass jsonstrict.Object.
func EncodeCLIReceipt(payload any, profile, command string) ([]byte, error) {
	spec, known := ReceiptSpecs()[command]
	if !known {
		return nil, fmt.Errorf("Unknown receipt command: %s", command)
	}
	if profile != "cli" && profile != "mcp" {
		return nil, errors.New("Invalid output profile")
	}
	row, err := members(unwrap(payload))
	if err != nil {
		return nil, err
	}
	var fields *rule
	if profile == "mcp" {
		fields = spec.success
		if get(row, "ok") == false {
			fields = spec.failure
		}
	}
	data, err := projectRecord(row, fields, command)
	if err != nil {
		return nil, err
	}
	var e encoder
	frame := e.frame(data)
	if profile == "mcp" && len(frame) > MCPOutputLimitBytes {
		frame = e.reduce(data, command)
	}
	if e.err != nil {
		return nil, e.err
	}
	return frame, nil
}

// unwrap keeps named string and boolean values on the same path as decoded
// input. Struct pointers implement optional fields in the Go port contracts.
func unwrap(value any) any {
	v := reflect.ValueOf(value)
	for v.Kind() == reflect.Pointer {
		if v.IsNil() {
			return nil
		}
		v = v.Elem()
		value = v.Interface()
	}
	switch v.Kind() {
	case reflect.String:
		if _, number := value.(json.Number); !number {
			return v.String()
		}
	case reflect.Bool:
		return v.Bool()
	}
	return value
}

// members extracts only the immediate record. Unselected nested values never
// reach traversal or strict JSON serialization on the MCP path.
func members(value any) (object, error) {
	if o, ok := value.(object); ok {
		return o, nil
	}
	v := reflect.ValueOf(value)
	var fields object
	switch v.Kind() {
	case reflect.Map:
		if v.Type().Key().Kind() != reflect.String {
			return nil, errors.New("Receipt keys must be strings")
		}
		for _, key := range v.MapKeys() {
			fields = append(fields, jsonstrict.Field{Key: key.String(), Value: v.MapIndex(key).Interface()})
		}
		slices.SortFunc(fields, func(a, b jsonstrict.Field) int { return strings.Compare(a.Key, b.Key) })
	case reflect.Struct:
		for i := range v.NumField() {
			f := v.Type().Field(i)
			key, _, _ := strings.Cut(f.Tag.Get("json"), ",")
			if !f.IsExported() || key == "-" {
				continue
			}
			if key == "" {
				key = f.Name
			}
			fields = append(fields, jsonstrict.Field{Key: key, Value: v.Field(i).Interface()})
		}
	}
	return fields, nil
}

func get(o object, key string) any {
	for _, f := range o {
		if f.Key == key {
			return unwrap(f.Value)
		}
	}
	return nil
}

func truthy(value any) bool {
	v := reflect.ValueOf(value)
	switch v.Kind() {
	case reflect.Invalid:
		return false
	case reflect.Map, reflect.Slice, reflect.Array, reflect.String:
		return v.Len() != 0
	default:
		return !v.IsZero()
	}
}

func semanticBoolean(key string) bool {
	switch key {
	case "ok", "intent_aligned", "staged", "partial", "advanced", "proxy_ok", "running", "reachable", "vacuous":
		return true
	}
	return false
}

func keep(row object, r *rule, command, key string, value any) bool {
	if value == nil || (value == false && !semanticBoolean(key)) {
		return false
	}
	switch key {
	case "pool_instance_id", "thread_id", "turn_id":
		if r.lease || command == "wait" || command == "abort" {
			return get(row, "state") == "UNKNOWN"
		}
	case "raw_text", "summary":
		if command == "exec" {
			out, _ := get(row, "out").(string)
			if get(row, "ok") == true && strings.TrimSpace(out) != "" {
				return false
			}
			if key == "summary" && reflect.DeepEqual(value, get(row, "raw_text")) {
				return false
			}
		}
	case "delegations", "dirty_paths", "hotspot_advisories", "protect", "assumptions", "reason", "detail", "goal", "gate":
		return truthy(value)
	}
	return !r.contract || truthy(value)
}

func projectRecord(row object, r *rule, command string) (object, error) {
	result := object{}
	if r == nil {
		for _, f := range row {
			item, err := project(unwrap(f.Value), field{})
			if err != nil {
				return nil, err
			}
			result = append(result, jsonstrict.Field{Key: f.Key, Value: item})
		}
		return result, nil
	}
	for _, f := range r.fields {
		item := get(row, f.name)
		if !keep(row, r, command, f.name, item) {
			continue
		}
		if command == "consult" && f.name == "raw_text" {
			body, ok := item.(string)
			if !ok {
				return nil, errors.New("consult raw_text must be a string")
			}
			item = textbudget.ClipUTF8(body, ConsultInlineTextBytes)
		}
		projected, err := project(item, f)
		if err != nil {
			return nil, err
		}
		result = append(result, jsonstrict.Field{Key: f.name, Value: projected})
	}
	return result, nil
}

func project(value any, f field) (any, error) {
	v := reflect.ValueOf(value)
	_, ordered := value.(object)
	if !ordered && (v.Kind() == reflect.Array || v.Kind() == reflect.Slice) {
		rows := make([]any, v.Len())
		for i := range rows {
			item, err := project(unwrap(v.Index(i).Interface()), f)
			if err != nil {
				return nil, err
			}
			rows[i] = item
		}
		return rows, nil
	}
	if f.nested == nil && !ordered && v.Kind() != reflect.Map && v.Kind() != reflect.Struct {
		return value, nil
	}
	row, err := members(value)
	if err != nil {
		return nil, err
	}
	if f.byID {
		// The keys here are user identifiers, never field names.
		out := object{}
		for _, item := range row {
			projected, err := project(unwrap(item.Value), field{nested: f.nested})
			if err != nil {
				return nil, err
			}
			out = append(out, jsonstrict.Field{Key: item.Key, Value: projected})
		}
		return out, nil
	}
	return projectRecord(row, f.nested, "")
}
