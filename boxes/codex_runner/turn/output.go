package turn

import (
	"bytes"
	"fmt"
	"slices"
	"strings"
	"time"

	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/textbudget"
)

const (
	tailBytes             = 16384
	maxPeriod             = 256
	maxIdenticalSuccesses = 8
)

type messageInfo struct {
	phase, delivery string
	gap             bool
}
type delta struct{ key, value string }
type signature struct{ sid, cwd, command, output string }
type outputState struct {
	meta        map[string]messageInfo
	deltas      []delta
	tail        []byte
	final       string
	incomplete  bool
	lastCommand signature
	repeats     int
}

func (o *outputState) remember(item Message, incomplete bool) {
	if key, ok := item["id"].(string); ok {
		m := o.meta[key]
		if value := text(item["phase"]); value != "" {
			m.phase = value
		}
		if value := text(item["delivery"]); value != "" {
			m.delivery = value
		}
		m.gap = m.gap || incomplete
		o.meta[key] = m
	}
}

func (o *outputState) eligible(key string) bool {
	info := o.meta[key]
	return info.phase != "commentary" && info.delivery != "async"
}

func (o *outputState) record(item Message, oversized bool) {
	if item["type"] != "agentMessage" {
		return
	}
	body := text(item["text"])
	if id, ok := item["id"].(string); ok {
		o.remember(item, oversized)
		if !o.eligible(id) {
			return
		}
		if body == "" {
			if o.meta[id].gap {
				o.final = ""
				o.incomplete = true
				return
			}
			var b strings.Builder
			for _, d := range o.deltas {
				if d.key == id {
					b.WriteString(d.value)
				}
			}
			body = b.String()
		}
	} else if item["phase"] == "commentary" || item["delivery"] == "async" {
		return
	} else if oversized {
		o.final = ""
		o.incomplete = true
		return
	}
	if body != "" {
		o.final = body
		o.incomplete = false
	}
}

func (t *Turn) RecordMessage(item Message, oversized bool) {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.output.record(item, oversized)
}

func (t *Turn) heartbeat(progress bool) {
	t.progress = t.progress || progress
	t.lastLiveness = time.Now()
}

func (t *Turn) recordDelta(params Message) bool {
	id, ok := params["itemId"].(string)
	value := text(params["delta"])
	o := &t.output
	if !ok || value == "" || !o.eligible(id) {
		return false
	}
	o.deltas = append(o.deltas, delta{id, value})
	o.tail = append(o.tail, value...)
	if len(o.tail) >= tailBytes {
		o.tail = o.tail[len(o.tail)-tailBytes:]
		period := bytes.Index(o.tail[1:], o.tail[:tailBytes-maxPeriod]) + 1
		if period > 0 && bytes.Equal(o.tail[period:], o.tail[:tailBytes-period]) {
			return true
		}
	}
	t.heartbeat(true)
	return false
}

func (o *outputState) repeated(sid string, item Message) bool {
	if item["type"] != "commandExecution" {
		return false
	}
	code, ok := item["exitCode"].(int)
	failed := item["status"] == "failed" || ok && code != 0
	out, cmd := text(item["aggregatedOutput"]), text(item["command"])
	limit := maxIdenticalSuccesses
	if failed {
		limit = runner.MaxConsecutiveCmdFailures
		out = ""
	}
	var sig signature
	if cmd != "" && (failed || ok && out != "") {
		sig = signature{sid, text(item["cwd"]), cmd, out}
	}
	if sig.command != "" && sig == o.lastCommand {
		o.repeats++
	} else {
		o.repeats = 1
	}
	o.lastCommand = sig
	return o.repeats >= limit
}

func (t *Turn) CommandRepeated(sid string, item Message) bool {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.output.repeated(sid, item)
}

func (t *Turn) result(status int, reason, detail string) Message {
	final := t.output.final
	metrics := t.usage.Snapshot(true)
	if status != 0 && final == "" {
		var b strings.Builder
		for _, d := range t.output.deltas {
			if t.output.eligible(d.key) {
				b.WriteString(d.value)
			}
		}
		final = b.String()
	}
	metrics["idle_for_sec"] = max(0, time.Since(t.lastLiveness).Seconds())
	metrics["partial_output_bytes"] = len(final)
	return Message{"status": status, "reason": reason, "detail": detail, "session_id": scalar(optional(t.sid)),
		"pool_instance_id": t.options.PoolInstanceID, "turn_id": scalar(optional(t.tid)), "pool_exited": t.poolExited,
		"started_attempt_ids": slices.Clone(t.started), "start_unknown": t.startUnknown, "final": final, "metrics": metrics}
}

func (t *Turn) Result(status int, reason, detail string) Message {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.result(status, reason, detail)
}

func (t *Turn) Complete(turn Message, oversized bool) Message {
	t.mu.Lock()
	defer t.mu.Unlock()
	items, _ := turn["items"].([]any)
	for _, raw := range items {
		item, _ := raw.(Message)
		t.output.record(item, false)
	}
	switch turn["status"] {
	case "turn_aborted", "interrupted":
		return t.result(130, "turn_interrupted", "")
	case "completed":
		if t.output.incomplete || oversized && t.output.final == "" {
			return t.result(1, "app_server_protocol_error", "Oversized app-server frame prevented confirmation of the complete final answer")
		}
		return t.result(0, "", "")
	default:
		failure := turn["error"]
		if failure == nil || failure == "" {
			failure = turn["status"]
		}
		return t.result(1, "turn_failed", textbudget.ClipUTF8(fmt.Sprint(failure), 500))
	}
}
