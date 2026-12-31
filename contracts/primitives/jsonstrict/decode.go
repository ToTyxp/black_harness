// Package jsonstrict implements BBX's UTF-8 JSON wire contract.
package jsonstrict

import (
	"encoding/json"
	"fmt"
	"io"
	"strconv"
	"strings"
	"unicode/utf16"
	"unicode/utf8"

	"bbx-go/vocab"
)

// Recursion limit on the frozen reference.
const maxDepth = 1000

type StrictJSONError struct {
	Message   string
	Duplicate bool
}

func (e *StrictJSONError) Error() string { return e.Message }

func invalid(message string) error { return &StrictJSONError{Message: message} }

func duplicate(key string) error {
	return &StrictJSONError{Message: "Duplicate JSON key: " + key, Duplicate: true}
}

// Load translates strict decode failures into stable CLI or MCP errors.
func Load(data []byte, phase string) (any, error) {
	value, err := Decode(data)
	if err == nil {
		return value, nil
	}
	if phase == "" {
		phase = "cli"
	}
	code := "INVALID_JSON"
	if err.(*StrictJSONError).Duplicate {
		code = "DUPLICATE_KEY"
	}
	failure := vocab.NewError(phase, code, err.Error())
	failure.ExitCode = 2
	return nil, failure
}

// Read consumes one complete document, leaving stream ownership with its caller.
func Read(stream io.Reader) (any, error) {
	data, err := io.ReadAll(stream)
	if err != nil {
		return nil, err
	}
	return Decode(data)
}

// Decode preserves integers beyond the machine range as json.Number.
func Decode(data []byte) (any, error) {
	return decode(data, false)
}

// DecodeOrdered keeps every object as an Object, including nested ones.
// Use it when the original field order is part of a serialized reply.
func DecodeOrdered(data []byte) (any, error) {
	return decode(data, true)
}

func decode(data []byte, ordered bool) (any, error) {
	s := string(data)
	if !utf8.ValidString(s) {
		return nil, utf8Failure(s)
	}
	p := parser{text: s, ordered: ordered}
	if strings.HasPrefix(s, "\ufeff") {
		return nil, p.syntax("Unexpected UTF-8 BOM (decode using utf-8-sig)", 0)
	}
	value, err := p.value(0)
	if err != nil {
		return nil, err
	}
	p.space()
	if p.pos != len(s) {
		return nil, p.syntax("Extra data", p.pos)
	}
	if p.valueError != nil {
		return nil, p.valueError
	}
	return value, nil
}

// Match the wire diagnostic's byte offsets for malformed UTF-8.
func utf8Failure(s string) error {
	i := 0
	for {
		r, n := utf8.DecodeRuneInString(s[i:])
		if r == utf8.RuneError && n == 1 {
			break
		}
		i += n
	}
	end := i + 1
	reason := "invalid start byte"
	if !utf8.FullRuneInString(s[i:end]) {
		reason = "invalid continuation byte"
		for end < len(s) && !utf8.FullRuneInString(s[i:end+1]) {
			end++
		}
		if end == len(s) {
			reason = "unexpected end of data"
		}
	}
	if end == i+1 {
		return invalid(fmt.Sprintf("'utf-8' codec can't decode byte 0x%02x in position %d: %s", s[i], i, reason))
	}
	return invalid(fmt.Sprintf("'utf-8' codec can't decode bytes in position %d-%d: %s", i, end-1, reason))
}

type parser struct {
	text    string
	pos     int
	ordered bool
	// The reference checks value strings only after the whole document and
	// all object hooks have succeeded. Key checks run in each object's hook.
	valueError error
}

func (p *parser) syntax(message string, pos int) error {
	prefix := p.text[:pos]
	line := 1 + strings.Count(prefix, "\n")
	column := 1 + utf8.RuneCountInString(prefix[strings.LastIndexByte(prefix, '\n')+1:])
	return invalid(fmt.Sprintf("%s: line %d column %d (char %d)", message, line, column, utf8.RuneCountInString(prefix)))
}

func (p *parser) space() {
	p.pos = len(p.text) - len(strings.TrimLeft(p.text[p.pos:], " \n\r\t"))
}

func (p *parser) take(s string) bool {
	if !strings.HasPrefix(p.text[p.pos:], s) {
		return false
	}
	p.pos += len(s)
	return true
}

func (p *parser) value(depth int) (any, error) {
	if depth > maxDepth {
		return nil, invalid("maximum recursion depth exceeded while decoding JSON")
	}
	p.space()
	switch {
	case p.take("null"):
		return nil, nil
	case p.take("true"):
		return true, nil
	case p.take("false"):
		return false, nil
	case p.take("\""):
		return p.quoted(&p.valueError)
	case p.take("["):
		return p.container(depth, "]")
	case p.take("{"):
		return p.container(depth, "}")
	}
	for _, symbol := range []string{"NaN", "Infinity", "-Infinity"} {
		if p.take(symbol) {
			return nil, invalid("Non-finite JSON number: " + symbol)
		}
	}
	start := p.pos
	p.take("-")
	if !p.take("0") && !p.digits() {
		return nil, p.syntax("Expecting value", start)
	}
	suffix := p.pos
	if p.take(".") && !p.digits() {
		p.pos = suffix
	}
	exponent := p.pos
	if p.take("e") || p.take("E") {
		if !p.take("+") {
			p.take("-")
		}
		if !p.digits() {
			p.pos = exponent
		}
	}
	return number(p.text[start:p.pos])
}

func (p *parser) digits() bool {
	start := p.pos
	for p.pos < len(p.text) && '0' <= p.text[p.pos] && p.text[p.pos] <= '9' {
		p.pos++
	}
	return start < p.pos
}

func floatingToken(raw string) bool {
	return strings.ContainsAny(raw, ".Ee")
}

func finiteFloat(raw string) (float64, error) {
	v, err := strconv.ParseFloat(normalizeDecimalExponent(raw), 64)
	if err != nil {
		return 0, invalid("Non-finite JSON number: " + raw)
	}
	return v, nil
}

func number(raw string) (any, error) {
	if floatingToken(raw) {
		return finiteFloat(raw)
	}
	n, err := vocab.ParseInteger(raw)
	if err != nil {
		return nil, invalid(err.Error())
	}
	return WireInteger(n), nil
}

// IntegerValue validates wire tokens. Only an Integer constructed in memory
// may temporarily exceed the external decimal conversion limit.
func IntegerValue(v any) (vocab.Integer, bool) {
	switch value := v.(type) {
	case vocab.Integer:
		return value, true
	case int:
		return vocab.IntegerOf(value), true
	case json.Number:
		n, err := vocab.ParseInteger(value.String())
		return n, err == nil
	default:
		return vocab.Integer{}, false
	}
}

// WireInteger preserves Decode's map values without a float conversion.
// Keep an unencodable intermediate typed so a later adjustment can consume
// it and neither the standard nor the strict encoder can publish it.
func WireInteger(x vocab.Integer) any {
	if n, ok := x.Int(); ok {
		return n
	}
	token := x.String()
	if vocab.CheckIntegerEncoding(token) != nil {
		return x
	}
	return json.Number(token)
}

// ParseFloat can bound a very long exponent before applying the mantissa's
// decimal shift. Combine opposing powers first, without rounding any digits.
// The caller has already checked the JSON number grammar.
func normalizeDecimalExponent(raw string) string {
	i := strings.IndexAny(raw, "eE")
	if i < 0 {
		return raw
	}
	mantissa, power := raw[:i], raw[i+1:]
	positive := strings.TrimPrefix(mantissa, "-")
	sign := mantissa[:len(mantissa)-len(positive)]
	whole, fraction, _ := strings.Cut(positive, ".")
	digits := strings.TrimLeft(whole+fraction, "0")
	shift := len(digits) - len(fraction) - 1
	if digits == "" || shift == 0 || (shift > 0) != (power[0] == '-') {
		return raw
	}

	// Opposite signs make the sum safe. A power outside int64 still
	// dominates any representable mantissa, even after normalization.
	if n, err := strconv.ParseInt(power, 10, 64); err == nil {
		power = strconv.FormatInt(n+int64(shift), 10)
	}
	digits = strings.TrimRight(digits, "0")
	if len(digits) > 1 {
		digits = digits[:1] + "." + digits[1:]
	}
	return sign + digits + "e" + power
}

func (p *parser) container(depth int, end string) (any, error) {
	items := []any{}
	fields := map[string]any{}
	ordered := Object{}
	kind := "array"
	if end == "}" {
		kind = "object"
	}
	var objectError error
	p.space()
	if !p.take(end) {
		for {
			var key string
			if kind == "object" {
				if !p.take("\"") {
					return nil, p.syntax("Expecting property name enclosed in double quotes", p.pos)
				}
				k, err := p.quoted(&objectError)
				if err != nil {
					return nil, err
				}
				key = k
				p.space()
				if !p.take(":") {
					return nil, p.syntax("Expecting ':' delimiter", p.pos)
				}
			}
			child, err := p.value(depth + 1)
			if err != nil {
				return nil, err
			}
			if kind == "array" {
				items = append(items, child)
			} else {
				if _, ok := fields[key]; ok && objectError == nil {
					objectError = duplicate(key)
				}
				fields[key] = child
				if p.ordered {
					ordered = append(ordered, Field{key, child})
				}
			}
			p.space()
			if p.take(end) {
				break
			}
			comma := p.pos
			if !p.take(",") {
				return nil, p.syntax("Expecting ',' delimiter", p.pos)
			}
			p.space()
			if p.take(end) {
				return nil, p.syntax("Illegal trailing comma before end of "+kind, comma)
			}
		}
	}
	if objectError != nil {
		return nil, objectError
	}
	if kind == "array" {
		return items, nil
	}
	if p.ordered {
		return ordered, nil
	}
	return fields, nil
}

func (p *parser) hexRune() (rune, error) {
	start := p.pos
	if len(p.text)-start >= 4 {
		n, err := strconv.ParseUint(p.text[start:start+4], 16, 16)
		if err == nil {
			p.pos += 4
			return rune(n), nil
		}
	}
	return 0, p.syntax("Invalid \\uXXXX escape", start-1)
}

func (p *parser) unicodeEscape() (rune, error) {
	r, err := p.hexRune()
	next := p.pos
	if r >= 0xd800 && r <= 0xdbff && p.take("\\u") {
		low, err := p.hexRune()
		if err != nil {
			return 0, err
		}
		if scalar := utf16.DecodeRune(r, low); scalar != utf8.RuneError {
			return scalar, nil
		}
		p.pos = next
	}
	return r, err
}

// Count the first consecutive run of unpaired surrogates by looking ahead
// on a copy, leaving the original parser to finish checking the syntax.
func (p parser) surrogateError(first rune, offset int) error {
	n := 1
	for p.take("\\u") {
		r, err := p.unicodeEscape()
		if err != nil || !utf16.IsSurrogate(r) {
			break
		}
		n++
	}
	if n > 1 {
		return invalid(fmt.Sprintf("'utf-8' codec can't encode characters in position %d-%d: surrogates not allowed", offset, offset+n-1))
	}
	return invalid(fmt.Sprintf("'utf-8' codec can't encode character '\\u%04x' in position %d: surrogates not allowed", first, offset))
}

func (p *parser) quoted(deferred *error) (string, error) {
	var b strings.Builder
	start := p.pos - 1
	for p.pos < len(p.text) {
		c := p.text[p.pos]
		p.pos++
		switch {
		case c == '"':
			return b.String(), nil
		case c < 0x20:
			return "", p.syntax("Invalid control character at", p.pos-1)
		case c != '\\':
			b.WriteByte(c)
		case p.pos == len(p.text):
			return "", p.syntax("Unterminated string starting at", start)
		case p.take("u"):
			r, err := p.unicodeEscape()
			if err != nil {
				return "", err
			}
			if utf16.IsSurrogate(r) && *deferred == nil {
				*deferred = p.surrogateError(r, utf8.RuneCountInString(b.String()))
			}
			b.WriteRune(r)
		default:
			i := strings.IndexByte("\"\\/bfnrt", p.text[p.pos])
			if i < 0 {
				return "", p.syntax("Invalid \\escape", p.pos-1)
			}
			b.WriteByte("\"\\/\b\f\n\r\t"[i])
			p.pos++
		}
	}
	return "", p.syntax("Unterminated string starting at", start)
}
