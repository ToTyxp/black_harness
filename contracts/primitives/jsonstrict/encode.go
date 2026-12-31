package jsonstrict

import (
	"cmp"
	"encoding/json"
	"fmt"
	"math"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"unicode/utf16"
	"unicode/utf8"

	"bbx-go/vocab"
)

// Object preserves insertion order. Ordinary Go maps are emitted in key order.
type Object []Field

type Field struct {
	Key   string
	Value any
}

type Options struct {
	EnsureASCII bool
	SortKeys    bool
	Indent      *string
	Separators  *[2]string
}

// Marshal applies the reference's default escaping and spacing.
func Marshal(value any) ([]byte, error) {
	return MarshalWith(value, Options{EnsureASCII: true})
}

func MarshalWith(value any, opts Options) ([]byte, error) {
	w := encoder{opts: opts, comma: ", ", colon: ": "}
	if opts.Indent != nil {
		w.comma = ","
	}
	if opts.Separators != nil {
		w.comma, w.colon = opts.Separators[0], opts.Separators[1]
	}
	if err := w.value(value, 0); err != nil {
		return nil, err
	}
	if !utf8.ValidString(w.String()) {
		return nil, invalid("Invalid UTF-8 in JSON formatting")
	}
	return []byte(w.String()), nil
}

type encoder struct {
	strings.Builder
	opts         Options
	comma, colon string
}

func (w *encoder) newline(depth int) {
	if w.opts.Indent != nil {
		w.WriteByte('\n')
		w.WriteString(strings.Repeat(*w.opts.Indent, depth))
	}
}

func (w *encoder) quote(s string) error {
	if !utf8.ValidString(s) {
		return invalid("Invalid UTF-8 in JSON string")
	}
	w.WriteByte('"')
	for _, r := range s {
		switch i := strings.IndexRune("\"\\\b\f\n\r\t", r); {
		case i >= 0:
			w.WriteByte('\\')
			w.WriteByte("\"\\bfnrt"[i])
		case r < 0x20 || (w.opts.EnsureASCII && r > 0x7e):
			if r > 0xffff {
				hi, lo := utf16.EncodeRune(r)
				fmt.Fprintf(&w.Builder, "\\u%04x\\u%04x", hi, lo)
			} else {
				fmt.Fprintf(&w.Builder, "\\u%04x", r)
			}
		default:
			w.WriteRune(r)
		}
	}
	w.WriteByte('"')
	return nil
}

func (w *encoder) floating(v float64) error {
	if math.IsInf(v, 0) || math.IsNaN(v) {
		name := strings.ToLower(strings.TrimPrefix(strconv.FormatFloat(v, 'g', -1, 64), "+"))
		return invalid("Out of range float values are not JSON compliant: " + name)
	}
	abs := math.Abs(v)
	if abs >= 1e16 || abs > 0 && abs < 1e-4 {
		w.WriteString(strconv.FormatFloat(v, 'e', -1, 64))
	} else {
		s := strconv.FormatFloat(v, 'f', -1, 64)
		w.WriteString(s)
		if !strings.Contains(s, ".") {
			w.WriteString(".0")
		}
	}
	return nil
}

func (w *encoder) value(value any, depth int) error {
	if depth > maxDepth {
		return invalid("maximum recursion depth exceeded while encoding JSON")
	}
	switch v := value.(type) {
	case []byte:
		return invalid("Object of type bytes is not JSON serializable")
	case Object:
		return w.object(slices.Clone(v), depth, w.opts.SortKeys)
	case vocab.Integer:
		token, err := v.MarshalJSON()
		if err != nil {
			return invalid(err.Error())
		}
		w.Write(token)
		return nil
	case json.Number:
		if !json.Valid([]byte(v)) || strings.TrimSpace(string(v)) != string(v) || !strings.ContainsRune("-0123456789", rune(v[0])) {
			return invalid("Invalid JSON number: " + string(v))
		}
		raw := string(v)
		if floatingToken(raw) {
			f, err := finiteFloat(raw)
			if err != nil {
				return err
			}
			return w.floating(f)
		}
		if err := vocab.CheckIntegerEncoding(raw); err != nil {
			return invalid(err.Error())
		}
		if raw == "-0" {
			raw = "0"
		}
		w.WriteString(raw)
		return nil
	}
	v := reflect.ValueOf(value)
	switch v.Kind() {
	case reflect.Invalid:
		w.WriteString("null")
	case reflect.String:
		return w.quote(v.String())
	case reflect.Bool:
		w.WriteString(strconv.FormatBool(v.Bool()))
	case reflect.Int, reflect.Int8, reflect.Int16, reflect.Int32, reflect.Int64:
		w.WriteString(strconv.FormatInt(v.Int(), 10))
	case reflect.Uint, reflect.Uint8, reflect.Uint16, reflect.Uint32, reflect.Uint64:
		w.WriteString(strconv.FormatUint(v.Uint(), 10))
	case reflect.Float32, reflect.Float64:
		return w.floating(v.Float())
	case reflect.Map:
		fields := make(Object, 0, v.Len())
		it := v.MapRange()
		for it.Next() {
			key := reflect.ValueOf(it.Key().Interface())
			if key.Kind() != reflect.String {
				return invalid("JSON object keys must be strings")
			}
			fields = append(fields, Field{key.String(), it.Value().Interface()})
		}
		return w.object(fields, depth, true)
	case reflect.Slice, reflect.Array:
		w.WriteByte('[')
		for i := 0; i < v.Len(); i++ {
			if i > 0 {
				w.WriteString(w.comma)
			}
			w.newline(depth + 1)
			if err := w.value(v.Index(i).Interface(), depth+1); err != nil {
				return err
			}
		}
		if v.Len() > 0 {
			w.newline(depth)
		}
		w.WriteByte(']')
	default:
		return invalid(fmt.Sprintf("Object of type %T is not JSON serializable", value))
	}
	return nil
}

func (w *encoder) object(fields Object, depth int, sortKeys bool) error {
	if sortKeys {
		slices.SortFunc(fields, func(a, b Field) int { return cmp.Compare(a.Key, b.Key) })
	}
	seen := make(map[string]bool, len(fields))
	w.WriteByte('{')
	for i, f := range fields {
		if seen[f.Key] {
			return duplicate(f.Key)
		}
		seen[f.Key] = true
		if i > 0 {
			w.WriteString(w.comma)
		}
		w.newline(depth + 1)
		if err := w.quote(f.Key); err != nil {
			return err
		}
		w.WriteString(w.colon)
		if err := w.value(f.Value, depth+1); err != nil {
			return err
		}
	}
	if len(fields) > 0 {
		w.newline(depth)
	}
	w.WriteByte('}')
	return nil
}
