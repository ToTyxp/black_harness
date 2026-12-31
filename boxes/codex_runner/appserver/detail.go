package appserver

import (
	"fmt"
	"maps"
	"slices"
	"strings"

	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/textbudget"
	"bbx-go/vocab"
)

// ErrorDetail keeps the original string and the member order of wire errors.
func ErrorDetail(value any) string {
	const limit = 500
	if s, ok := value.(string); ok {
		return textbudget.ClipUTF8(s, limit)
	}
	return textbudget.ClipUTF8(diagnostic(value), limit)
}

// Only failed turn completions substitute the status for an empty error.
// RPC rejections retain false, zero and empty containers verbatim.
func FailureDetail(failure, status any) string {
	if !present(failure) {
		failure = status
	}
	return ErrorDetail(failure)
}

func diagnostic(value any) string {
	switch x := value.(type) {
	case nil:
		return "None"
	case bool:
		if x {
			return "True"
		}
		return "False"
	case string:
		return vocab.QuoteDiagnostic(x)
	case float64:
		if data, err := jsonstrict.Marshal(x); err == nil {
			return string(data)
		}
		return strings.TrimPrefix(strings.ToLower(fmt.Sprint(x)), "+")
	case jsonstrict.Object:
		fields := make([]string, 0, len(x))
		for _, field := range x {
			fields = append(fields, vocab.QuoteDiagnostic(field.Key)+": "+diagnostic(field.Value))
		}
		return "{" + strings.Join(fields, ", ") + "}"
	case Message:
		// Only direct Go callers supply unordered maps.
		fields := make([]string, 0, len(x))
		for _, key := range slices.Sorted(maps.Keys(x)) {
			fields = append(fields, vocab.QuoteDiagnostic(key)+": "+diagnostic(x[key]))
		}
		return "{" + strings.Join(fields, ", ") + "}"
	case []any:
		items := make([]string, len(x))
		for i, v := range x {
			items[i] = diagnostic(v)
		}
		return "[" + strings.Join(items, ", ") + "]"
	default:
		return fmt.Sprint(value)
	}
}
