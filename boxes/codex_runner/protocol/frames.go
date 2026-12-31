package protocol

import (
	"bufio"
	"bytes"
	"io"
	"strings"
	"unicode/utf8"

	"bbx-go/contracts/primitives/jsonstrict"
)

const (
	tokenLimit    = 4096
	envelopeLimit = 8192
	fieldCost     = 32
	nestingLimit  = 256
)

// ReadFrame keeps the field order of RPC errors and turn failure details.
// Oversized messages retain only routing and bounded diagnostic fields.
func ReadFrame(r *bufio.Reader) (Message, error) { return readFrame(r, MessageLimit) }

func readFrame(r *bufio.Reader, limit int) (Message, error) {
	var prefix []byte
	for {
		block, err := r.ReadSlice('\n')
		prefix = append(prefix, block...)
		switch err {
		case io.EOF:
			if len(prefix) == 0 {
				return nil, io.EOF
			}
			if len(prefix) > limit {
				return nil, PoolProtocolError("Truncated oversized frame")
			}
			return nil, PoolProtocolError("Truncated frame")
		case nil, bufio.ErrBufferFull:
			if len(prefix) > limit {
				return project(prefix, r)
			}
			if err == nil {
				return decodeAppFrame(prefix)
			}
		default:
			return nil, err
		}
	}
}

func decodeAppFrame(line []byte) (Message, error) {
	raw, err := jsonstrict.DecodeOrdered(line)
	if err != nil {
		return nil, PoolProtocolError("Invalid pool message JSON")
	}
	root, ok := raw.(jsonstrict.Object)
	if !ok {
		return nil, PoolProtocolError("Expected a JSON object")
	}
	return frameValue(root, "frame").(Message), nil
}

// ErrorPayload supplies the regular map view to structured error consumers.
// The input is already decoded. Keep the ordered value for diagnostics.
func ErrorPayload(raw any) any { return frameValue(raw, "") }

func frameValue(value any, position string) any {
	switch v := value.(type) {
	case jsonstrict.Object:
		out := make(Message, len(v))
		for _, field := range v {
			switch {
			case field.Key == "error" && (position == "frame" || position == "turn"):
				out[field.Key] = field.Value
			case position == "frame" && field.Key == "params", position == "params" && field.Key == "turn":
				out[field.Key] = frameValue(field.Value, field.Key)
			default:
				out[field.Key] = frameValue(field.Value, "")
			}
		}
		return out
	case []any:
		array := make([]any, len(v))
		for i, item := range v {
			array[i] = frameValue(item, "")
		}
		return array
	default:
		return value
	}
}

// Restrict read-ahead on the shared stream to the remainder of this frame.
type lineTail struct{ stream *bufio.Reader }

func (t lineTail) Read(dst []byte) (int, error) {
	if _, err := t.stream.Peek(1); err != nil {
		return 0, err
	}
	data, _ := t.stream.Peek(min(len(dst), t.stream.Buffered()))
	if end := bytes.IndexByte(data, '\n'); end >= 0 {
		data = data[:end+1]
	}
	n := copy(dst, data)
	_, err := t.stream.Discard(n)
	return n, err
}

type fields map[string]fields

func controlFields() fields {
	failure := fields{"message": nil, "code": nil}
	parent := fields{}
	thread := fields{"id": nil, "cwd": nil}
	for _, key := range ParentKeys() {
		parent[key] = nil
		thread[key] = nil
	}
	spawn := fields{}
	for _, key := range SpawnKeys() {
		spawn[key] = parent
	}
	thread["source"] = fields{"subAgent": spawn}
	params := fields{
		"threadId": nil, "conversationId": nil, "turnId": nil, "itemId": nil, "delivery": nil,
		"thread": thread,
		"turn":   {"id": nil, "status": nil, "rootTurnId": nil, "error": failure},
		"item":   {"id": nil, "type": nil, "phase": nil, "delivery": nil, "status": nil, "exitCode": nil, "tool": nil, "agentThreadId": nil, "receiverThreadIds": nil},
	}
	return fields{"id": nil, "method": nil, "error": failure, "params": params, "result": params}
}

type envelope struct {
	stream  *bufio.Reader
	current rune
	err     error
	space   int
}

func project(prefix []byte, rest *bufio.Reader) (Message, error) {
	p := envelope{stream: bufio.NewReaderSize(io.MultiReader(bytes.NewReader(prefix), lineTail{rest}), chunkSize), space: envelopeLimit}
	p.next()
	p.skipSpace()
	if p.current != '{' {
		return nil, PoolProtocolError("Unexpected JSON value")
	}
	result, err := p.object(controlFields(), 1, nil)
	p.skipSpace()
	if p.err != nil {
		return nil, p.err
	}
	if err != nil {
		return nil, err
	}
	if p.current != '\n' {
		return nil, PoolProtocolError("Incomplete oversized frame")
	}
	result["_oversized"] = true
	return result, nil
}

func (p *envelope) next() {
	c, n, err := p.stream.ReadRune()
	if err == io.EOF {
		err = PoolProtocolError("Truncated oversized frame")
	}
	if c == utf8.RuneError && n == 1 {
		err = PoolProtocolError("Invalid frame UTF-8")
	}
	if err != nil {
		p.err = err
		c = '\n'
	}
	p.current = c
}

func (p *envelope) skipSpace() {
	for p.current == ' ' || p.current == '\t' || p.current == '\r' {
		p.next()
	}
}

func (p *envelope) reserve(value any) error {
	p.space -= fieldCost
	if text, ok := value.(string); ok {
		p.space -= len(text)
	}
	if p.space < 0 {
		return PoolProtocolError("Control envelope too large")
	}
	return nil
}

func (p *envelope) object(keep fields, depth int, ordered *jsonstrict.Object) (Message, error) {
	obj := Message{}
	p.next()
	p.skipSpace()
	if p.current != '}' {
		for {
			if p.current != '"' {
				return nil, PoolProtocolError("Unexpected JSON delimiter")
			}
			key, _, err := p.quoted()
			if err != nil {
				return nil, err
			}
			p.skipSpace()
			if p.current != ':' {
				return nil, PoolProtocolError("Unexpected JSON delimiter")
			}
			p.next()
			nested, wanted := keep[key]
			v, err := p.value(key, nested, wanted, depth)
			if err != nil {
				return nil, err
			}
			if wanted {
				if _, duplicate := obj[key]; duplicate {
					return nil, PoolProtocolError("Duplicate control field")
				}
				if err = p.reserve(v); err != nil {
					return nil, err
				}
				obj[key] = v
				if ordered != nil {
					*ordered = append(*ordered, jsonstrict.Field{Key: key, Value: v})
				}
			}
			p.skipSpace()
			if p.current != ',' {
				break
			}
			p.next()
			p.skipSpace()
		}
	}
	if p.current != '}' {
		return nil, PoolProtocolError("Unbalanced JSON")
	}
	p.next()
	return obj, nil
}

func (p *envelope) array(receivers bool, depth int) ([]any, error) {
	result := []any{}
	p.next()
	p.skipSpace()
	if p.current != ']' {
		for {
			v, err := p.value("", nil, receivers, depth)
			if err != nil {
				return nil, err
			}
			if receivers {
				if _, ok := v.(string); !ok {
					return nil, PoolProtocolError("Invalid receiver thread")
				}
				if err = p.reserve(v); err != nil {
					return nil, err
				}
				result = append(result, v)
			}
			p.skipSpace()
			if p.current != ',' {
				break
			}
			p.next()
		}
	}
	if p.current != ']' {
		return nil, PoolProtocolError("Unbalanced JSON")
	}
	p.next()
	return result, nil
}

func (p *envelope) value(key string, keep fields, wanted bool, depth int) (any, error) {
	p.skipSpace()
	if depth >= nestingLimit && (p.current == '{' || p.current == '[') {
		return nil, PoolProtocolError("JSON nesting limit")
	}
	switch p.current {
	case '{':
		if wanted && key == "error" {
			fields := jsonstrict.Object{}
			_, err := p.object(keep, depth+1, &fields)
			return fields, err
		}
		return p.object(keep, depth+1, nil)
	case '[':
		return p.array(wanted && key == "receiverThreadIds", depth+1)
	case '"':
		s, large, err := p.quoted()
		if large && wanted {
			if key == "message" || key == "error" {
				return "Oversized app-server error", nil
			}
			return nil, PoolProtocolError("Control string too large")
		}
		return s, err
	}
	var raw []byte
	for !strings.ContainsRune(" \t\r\n,]}", p.current) {
		raw = utf8.AppendRune(raw, p.current)
		if len(raw) > tokenLimit {
			return nil, PoolProtocolError("Invalid JSON literal")
		}
		p.next()
	}
	return jsonstrict.Decode(raw)
}

// Even when the token no longer fits, scan all remaining escapes and control
// characters. ReadRune also checks UTF-8 across arbitrary chunk boundaries.
func (p *envelope) quoted() (string, bool, error) {
	token := []byte{'"'}
	escape := 0
	for {
		p.next()
		c := p.current
		if c < ' ' {
			return "", false, PoolProtocolError("Invalid JSON control character")
		}
		if len(token) <= tokenLimit {
			token = utf8.AppendRune(token, c)
		}
		switch {
		case escape == 1 && c == 'u':
			escape = 5
		case escape == 1 && strings.ContainsRune("\"\\/bfnrt", c):
			escape = 0
		case escape > 1 && strings.ContainsRune("0123456789abcdefABCDEF", c):
			escape--
			if escape == 1 {
				escape = 0
			}
		case escape > 0:
			return "", false, PoolProtocolError("Invalid JSON escape")
		case c == '\\':
			escape = 1
		case c == '"':
			p.next()
			if len(token) > tokenLimit {
				return "", true, nil
			}
			raw, err := jsonstrict.Decode(token)
			if err != nil {
				return "", false, err
			}
			return raw.(string), false, nil
		}
	}
}
