// Package protocol owns the Codex pool's message and turn wire formats.
package protocol

import (
	"bufio"
	"bytes"
	"fmt"
	"io"
	"maps"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"unicode"
	"unicode/utf8"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/jsonstrict"
)

const (
	MessageLimit = 16 * 1024 * 1024
	State        = "pool-state.json"
	chunkSize    = 64 * 1024
)

type Message = map[string]any
type PoolProtocolError string

func (e PoolProtocolError) Error() string { return string(e) }

// TurnFrameType validates callback IDs even during a cancellation handshake.
func TurnFrameType(message Message) (string, error) {
	kind, _ := message["frame_type"].(string)
	switch kind {
	case "approval", "reserve_attempt":
		if id, _ := message["approval_id"].(int); id <= 0 {
			return "", PoolProtocolError("Invalid callback ID")
		}
	case "result":
		if _, ok := message["status"].(int); !ok {
			return "", PoolProtocolError("Invalid turn result")
		}
	case "started_attempt":
	default:
		return "", PoolProtocolError("Invalid turn frame type")
	}
	return kind, nil
}

func ValidLease(id, generation any) bool {
	name, _ := id.(string)
	number, _ := generation.(int)
	return strings.TrimFunc(name, leaseWhitespace) != "" && number > 0
}

func jsonBytes(v any) ([]byte, error) {
	payload, err := jsonstrict.MarshalWith(v, jsonstrict.Options{})
	if err != nil {
		return nil, PoolProtocolError("Invalid pool message JSON")
	}
	return payload, nil
}

// fitsResult counts escaped UTF-8, delimiters and the trailing newline without
// constructing a second copy of a potentially unbounded final answer.
func fitsResult(frame Message, final string, limit int) (bool, error) {
	if len(final) > limit {
		return false, nil
	}
	header := maps.Clone(frame)
	header["final"] = ""
	raw, err := jsonBytes(header)
	if err != nil {
		return false, err
	}
	remaining := limit - len(raw) - 1
	if len(final) > remaining {
		return false, nil
	}
	for len(final) > 0 {
		n := min(chunkSize, len(final))
		for n > 0 && n < len(final) && !utf8.RuneStart(final[n]) {
			n--
		}
		if n == 0 {
			return false, PoolProtocolError("Invalid pool message JSON")
		}
		encoded, err := jsonBytes(final[:n])
		if err != nil {
			return false, err
		}
		remaining -= len(encoded) - 2
		if remaining < 0 {
			return false, nil
		}
		final = final[n:]
	}
	return true, nil
}

// ResultFrame keeps settled attempt and stop evidence when dropping output.
func ResultFrame(result Message) (Message, error) {
	frame := Message{"frame_type": "result"}
	maps.Copy(frame, result)
	raw, ok := frame["final"]
	if !ok {
		return frame, nil
	}
	final, ok := raw.(string)
	if !ok {
		return nil, PoolProtocolError("Invalid turn result")
	}
	fits, err := fitsResult(frame, final, MessageLimit)
	if err != nil {
		return nil, err
	}
	if fits {
		return frame, nil
	}
	frame["status"] = 70
	frame["reason"] = "result_too_large"
	frame["can_retry_salvage"] = false
	frame["detail"] = fmt.Sprintf("Turn result exceeds the pool frame limit of %d bytes", MessageLimit)
	frame["final"] = ""
	previous, _ := frame["metrics"].(Message)
	metrics := Message{}
	maps.Copy(metrics, previous)
	metrics["partial_output_bytes"] = 0
	frame["metrics"] = metrics
	return frame, nil
}

func Encode(message Message) ([]byte, error) {
	raw, err := jsonBytes(message)
	if err != nil {
		return nil, err
	}
	if len(raw)+1 > MessageLimit {
		return nil, PoolProtocolError("Pool message exceeds the size limit")
	}
	return append(raw, '\n'), nil
}

func DecodeFrame(line []byte) (Message, error) {
	if len(line) > MessageLimit || !bytes.HasSuffix(line, []byte{'\n'}) {
		return nil, PoolProtocolError("Pool stream closed or returned an incomplete message")
	}
	raw, err := jsonstrict.Decode(line)
	if err != nil {
		return nil, PoolProtocolError("Invalid pool message JSON")
	}
	message, ok := raw.(Message)
	if !ok {
		return nil, PoolProtocolError("Expected a JSON object")
	}
	return message, nil
}

func ApprovalPayload(method string, params Message, decision *guard.RPCApprovalDecision) Message {
	accepted := guard.IsRPCApprovalMethod(method) && decision != nil && decision.Accept
	if method == guard.RPCPermissionsApproval {
		granted := Message{}
		if accepted {
			requested, _ := params["permissions"].(Message)
			for _, name := range []string{"fileSystem", "network"} {
				if request, present := requested[name]; present {
					granted[name] = request
				}
			}
		}
		return Message{"permissions": granted, "scope": "turn"}
	}
	if accepted {
		return Message{"decision": "accept"}
	}
	return Message{"decision": "decline"}
}

// ReadState checks the opened handle so a path substitution cannot change
// the verified file between its ownership check and its first-line read.
func ReadState(config string) (Message, error) {
	file, err := os.OpenFile(filepath.Join(config, State), os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	return readState(file)
}

func readState(file *os.File) (Message, error) {
	var info syscall.Stat_t
	if err := syscall.Fstat(int(file.Fd()), &info); err != nil {
		return nil, err
	}
	if int(info.Uid) != os.Getuid() || info.Mode != syscall.S_IFREG|0600 {
		return nil, PoolProtocolError("Invalid pool state file")
	}
	line, err := bufio.NewReader(io.LimitReader(file, MessageLimit+1)).ReadBytes('\n')
	if err != nil && err != io.EOF {
		return nil, err
	}
	return DecodeFrame(line)
}

// ParentKeys and SpawnKeys preserve the wire's accepted spellings and priority.
func ParentKeys() []string { return []string{"parentThreadId", "parent_thread_id"} }
func SpawnKeys() []string  { return []string{"thread_spawn", "threadSpawn"} }

// TurnID prefers the nested turn whenever present, even if its id is missing.
func TurnID(params Message) *string {
	id := params["turnId"]
	if turn, ok := params["turn"].(Message); ok {
		id = turn["id"]
	}
	value, _ := id.(string)
	if value == "" {
		return nil
	}
	return &value
}

// Python str.strip also treats the four ASCII separators as whitespace.
func leaseWhitespace(r rune) bool { return unicode.IsSpace(r) || r >= 0x1c && r <= 0x1f }
