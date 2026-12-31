package vocab

import (
	"fmt"
	"maps"
	"math"
	"slices"
	"strconv"
	"strings"
	"unicode"
)

// The frozen public diagnostics use Python repr for malformed wire values.
func repr(raw any) string {
	if s, ok := textValue(raw); ok {
		return QuoteDiagnostic(s)
	}
	switch v := raw.(type) {
	case nil:
		return "None"
	case float64:
		return floatRepr(v)
	case bool:
		if v {
			return "True"
		}
		return "False"
	case []any:
		values := make([]string, len(v))
		for i, item := range v {
			values[i] = repr(item)
		}
		return "[" + strings.Join(values, ", ") + "]"
	case map[string]any:
		// Go maps have no insertion order. Keep the diagnostic reproducible.
		values := make([]string, 0, len(v))
		for _, key := range slices.Sorted(maps.Keys(v)) {
			values = append(values, QuoteDiagnostic(key)+": "+repr(v[key]))
		}
		return "{" + strings.Join(values, ", ") + "}"
	}
	return fmt.Sprint(raw)
}

func floatRepr(v float64) string {
	abs := math.Abs(v)
	switch {
	case math.IsInf(v, 1):
		return "inf"
	case math.IsInf(v, -1):
		return "-inf"
	case math.IsNaN(v):
		return "nan"
	case abs >= 1e16 || (abs != 0 && abs < 1e-4):
		return strconv.FormatFloat(v, 'e', -1, 64)
	}
	value := strconv.FormatFloat(v, 'f', -1, 64)
	if !strings.Contains(value, ".") {
		value += ".0"
	}
	return value
}

// QuoteDiagnostic quotes a string as it appears in Python contract diagnostics.
func QuoteDiagnostic(s string) string {
	quote := '\''
	if strings.ContainsRune(s, quote) && !strings.ContainsRune(s, '"') {
		quote = '"'
	}
	var out strings.Builder
	out.WriteRune(quote)
	for _, r := range s {
		switch {
		case r == quote || r == '\\':
			out.WriteRune('\\')
			out.WriteRune(r)
		case r == '\n':
			out.WriteString("\\n")
		case r == '\t':
			out.WriteString("\\t")
		case r == '\r':
			out.WriteString("\\r")
		case unicode.IsPrint(r):
			out.WriteRune(r)
		case r <= 0xff:
			out.WriteString(fmt.Sprintf("\\x%02x", r))
		case r <= 0xffff:
			out.WriteString(fmt.Sprintf("\\u%04x", r))
		default:
			out.WriteString(fmt.Sprintf("\\U%08x", r))
		}
	}
	out.WriteRune(quote)
	return out.String()
}
