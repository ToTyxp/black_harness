package home

import (
	"bytes"
	"encoding/json"
	"math"
	"math/big"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

// The inherited profile is a TOML document. Keep source order for the
// generated file and convert to ordinary objects for a sorted JSON digest.
type table struct {
	values                   map[string]any
	order                    []string
	declared, dotted, sealed bool
}

func newTable() *table { return &table{values: make(map[string]any)} }

func (t *table) put(key string, value any) {
	t.values[key] = value
	t.order = append(t.order, key)
}

func (t *table) nested(keys []string, dotted bool) *table {
	for _, key := range keys {
		if t == nil || t.sealed {
			return nil
		}
		value, exists := t.values[key]
		if !exists {
			value = newTable()
			t.put(key, value)
		}
		if list, ok := value.([]*table); ok {
			t = list[len(list)-1]
		} else {
			t, _ = value.(*table)
		}
		// Dotted keys define each parent they traverse. Header-only
		// intermediates stay implicit and may be declared later.
		if dotted && t != nil {
			if t.declared {
				return nil
			}
			t.dotted = true
		}
	}
	return t
}

type reader struct{ raw string }

func (r *reader) take(prefix string) bool {
	var found bool
	r.raw, found = strings.CutPrefix(r.raw, prefix)
	return found
}

func (r *reader) spaces() { r.raw = strings.TrimLeft(r.raw, " \t") }

func (r *reader) skipLines() {
	for {
		r.spaces()
		if r.take("#") {
			_, r.raw, _ = strings.Cut(r.raw, "\n")
		} else if !r.take("\n") {
			return
		}
	}
}

func (r *reader) quoted() (string, bool) {
	quote := r.raw[:1]
	r.raw = r.raw[1:]
	multi := r.take(quote + quote)
	if multi {
		r.take("\n")
	}
	var out strings.Builder
	for len(r.raw) > 0 {
		if r.take(quote) {
			if !multi || r.take(quote+quote) {
				if multi {
					for i := 0; i < 2 && r.take(quote); i++ {
						out.WriteString(quote)
					}
				}
				return out.String(), true
			}
			out.WriteString(quote)
			continue
		}
		c := r.raw[0]
		if !multi && c == '\n' {
			return "", false
		}
		if quote == "\"" && c == '\\' {
			if multi && strings.HasPrefix(strings.TrimLeft(r.raw[1:], " \t"), "\n") {
				r.raw = strings.TrimLeft(r.raw[1:], " \t\n")
				continue
			}
			if len(r.raw) < 2 || !strings.ContainsRune("btnfr\"\\uU", rune(r.raw[1])) {
				return "", false
			}
			value, _, rest, err := strconv.UnquoteChar(r.raw, '"')
			if err != nil {
				return "", false
			}
			out.WriteRune(value)
			r.raw = rest
			continue
		}
		out.WriteByte(c)
		r.raw = r.raw[1:]
	}
	return "", false
}

func bareKey(b byte) bool {
	return b >= 'a' && b <= 'z' || b >= 'A' && b <= 'Z' || b >= '0' && b <= '9' || b == '_'
}

func (r *reader) keys() []string {
	var result []string
	for {
		r.spaces()
		if len(r.raw) == 0 {
			return nil
		}
		if r.raw[0] == '\'' || r.raw[0] == '"' {
			key, ok := r.quoted()
			if !ok {
				return nil
			}
			result = append(result, key)
		} else {
			n := 0
			for n < len(r.raw) && (bareKey(r.raw[n]) || r.raw[n] == '-') {
				n++
			}
			if n == 0 {
				return nil
			}
			result = append(result, r.raw[:n])
			r.raw = r.raw[n:]
		}
		r.spaces()
		if !r.take(".") {
			return result
		}
	}
}

var numeric = regexp.MustCompile("^[+-]?(0|[1-9](_?[0-9])*)(\\.[0-9](_?[0-9])*)?([eE][+-]?[0-9](_?[0-9])*)?$")
var integerBase = regexp.MustCompile("^0(x[0-9A-Fa-f](_?[0-9A-Fa-f])*|o[0-7](_?[0-7])*|b[01](_?[01])*)$")

func scalar(s string) any {
	switch s {
	case "true", "false":
		return s == "true"
	case "nan", "+nan", "-nan":
		return math.NaN()
	case "+inf", "inf", "-inf":
		if s == "-inf" {
			return math.Inf(-1)
		}
		return math.Inf(1)
	}
	if numeric.MatchString(s) || integerBase.MatchString(s) {
		if n, ok := new(big.Int).SetString(s, 0); ok {
			return json.Number(n.String())
		}
		if f, err := strconv.ParseFloat(s, 64); err == nil {
			return f
		}
	}
	return calendarValue(s)
}

func (r *reader) value() any {
	r.spaces()
	switch {
	case r.take("["):
		items := []any{}
		r.skipLines()
		for !r.take("]") {
			v := r.value()
			if v == nil {
				return nil
			}
			items = append(items, v)
			r.skipLines()
			if !r.take(",") {
				if !r.take("]") {
					return nil
				}
				break
			}
			r.skipLines()
		}
		return items
	case r.take("{"):
		obj := newTable()
		r.spaces()
		if !r.take("}") {
			for {
				if !r.assign(obj) {
					return nil
				}
				r.spaces()
				if r.take("}") {
					break
				}
				if !r.take(",") {
					return nil
				}
			}
		}
		obj.sealed = true
		return obj
	case strings.HasPrefix(r.raw, "\"") || strings.HasPrefix(r.raw, "'"):
		v, ok := r.quoted()
		if !ok {
			return nil
		}
		return v
	default:
		n := strings.IndexAny(r.raw, " \t\n,]}#")
		if n < 0 {
			n = len(r.raw)
		}
		if n == 10 && len(r.raw) > 13 && r.raw[4] == '-' && r.raw[7] == '-' && r.raw[n] == ' ' && r.raw[13] == ':' {
			r.raw = r.raw[:n] + "T" + r.raw[n+1:]
			return r.value()
		}
		token := r.raw[:n]
		r.raw = r.raw[n:]
		return scalar(token)
	}
}

func (r *reader) assign(current *table) bool {
	keys := r.keys()
	if keys == nil || !r.take("=") {
		return false
	}
	target := current.nested(keys[:len(keys)-1], true)
	key := keys[len(keys)-1]
	if target == nil || target.sealed || target.values[key] != nil {
		return false
	}
	value := r.value()
	if value == nil {
		return false
	}
	target.put(key, value)
	return true
}

func (r *reader) section(root *table) *table {
	array := r.take("[")
	keys := r.keys()
	if keys == nil || !r.take("]") || array && !r.take("]") {
		return nil
	}
	parent := root.nested(keys[:len(keys)-1], false)
	if parent == nil || parent.sealed {
		return nil
	}
	key := keys[len(keys)-1]
	if array {
		field, exists := parent.values[key]
		list, ok := field.([]*table)
		if exists && !ok {
			return nil
		}
		current := newTable()
		current.declared = true
		if !exists {
			parent.order = append(parent.order, key)
		}
		parent.values[key] = append(list, current)
		return current
	}
	t := parent.nested([]string{key}, false)
	if t == nil || t.declared || t.dotted || t.sealed {
		return nil
	}
	t.declared = true
	return t
}

// Invalid documents contribute no inherited settings, matching tomllib errors.
func parseTOML(data []byte) *table {
	if !utf8.Valid(data) || bytes.IndexFunc(data, forbiddenControl) >= 0 {
		return nil
	}
	r := reader{strings.NewReplacer("\r\n", "\n", "\r", "\n").Replace(string(data))}
	root := newTable()
	current := root
	r.skipLines()
	for len(r.raw) > 0 {
		if r.take("[") {
			current = r.section(root)
			if current == nil {
				return nil
			}
		} else if !r.assign(current) {
			return nil
		}
		r.spaces()
		if len(r.raw) > 0 && r.raw[0] != '#' && r.raw[0] != '\n' {
			return nil
		}
		r.skipLines()
	}
	return root
}

// Dates are rendered as strings when writing TOML, but the JSON digest
// rejects them. Preserve their type through the projection step.
type calendar struct{ kind, text string }

func calendarValue(s string) any {
	for _, layout := range []string{time.RFC3339, "2006-01-02T15:04:05", "2006-01-02", "15:04:05"} {
		dt, err := time.Parse(layout, strings.ToUpper(s))
		if err != nil {
			continue
		}
		if layout == "2006-01-02" {
			return calendar{"date", s}
		}
		kind, format := "datetime", "2006-01-02 15:04:05"
		if layout == "15:04:05" {
			kind, format = "time", layout
		}
		if dt.Nanosecond() >= 1000 {
			format += ".000000"
		}
		if layout == time.RFC3339 {
			format += "-07:00"
		}
		return calendar{kind, dt.Format(format)}
	}
	return nil
}

// Reject invalid controls throughout the document, including comments.
func forbiddenControl(r rune) bool {
	return r == 0x7f || r < 0x20 && r != '\t' && r != '\r' && r != '\n'
}
