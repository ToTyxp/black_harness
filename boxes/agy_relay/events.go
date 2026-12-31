package agyrelay

import (
	"errors"
	"fmt"
	"regexp"
	"strings"

	"bbx-go/contracts/ports/lead"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/textbudget"
	"bbx-go/vocab"
)

type object = jsonstrict.Object

// DecodeOrdered preserves both usage order and the field order in the final report.
func get(obj object, key string) any {
	for _, field := range obj {
		if field.Key == key {
			return field.Value
		}
	}
	return nil
}

func child(obj object, key string) object {
	value, _ := get(obj, key).(object)
	return value
}

func value(obj object, key string) string {
	v, _ := get(obj, key).(string)
	return v
}

var (
	reportStart = regexp.MustCompile("(?m)^[ \\t]*\\{")
	hexUUID     = regexp.MustCompile("^[a-fA-F0-9]{32}$")
)

func report(response string) (string, error) {
	body := strings.TrimSpace(strings.TrimSuffix(strings.TrimSpace(response), "```"))
	for _, start := range reportStart.FindAllStringIndex(body, -1) {
		raw, err := jsonstrict.DecodeOrdered([]byte(body[start[0]:]))
		if data, ok := raw.(object); err == nil && ok {
			encoded, err := jsonstrict.MarshalWith(data, jsonstrict.Options{})
			return string(encoded), err
		}
	}
	return "", vocab.NewError("lead", "INVALID_LEAD_REPORT", "Missing final squad JSON.")
}

func uuid(raw string) (string, error) {
	s := strings.ReplaceAll(strings.ReplaceAll(raw, "urn:", ""), "uuid:", "")
	s = strings.ReplaceAll(strings.Trim(s, "{}"), "-", "")
	if !hexUUID.MatchString(s) {
		return "", errors.New("badly formed hexadecimal UUID string")
	}
	s = strings.ToLower(s)
	return s[:8] + "-" + s[8:12] + "-" + s[12:16] + "-" + s[16:20] + "-" + s[20:], nil
}

type request struct {
	action, tier, lock string
	recipient, message string
}

func (r request) wire() (string, error) {
	fields := object{{Key: "bbx_relay", Value: r.action}, {Key: "tier", Value: r.tier}, {Key: "lock", Value: r.lock}}
	if r.recipient != "" {
		fields = append(fields, jsonstrict.Field{Key: "recipient", Value: r.recipient}, jsonstrict.Field{Key: "message", Value: r.message})
	}
	b, err := jsonstrict.MarshalWith(fields, jsonstrict.Options{Separators: &[2]string{",", ":"}})
	return string(b), err
}

func (r request) contact(step object) (string, error) {
	tool := value(step, "tool_name")
	if r.recipient != "" {
		args := child(child(step, "tool_info"), "parameters")
		if tool == "send_message" && value(args, "Recipient") == r.recipient && value(args, "Message") == r.message {
			return r.recipient, nil
		}
	} else if tool == "invoke_subagent" {
		agents, _ := get(child(step, "subagent_info"), "subagents").([]any)
		if len(agents) == 1 {
			squad, _ := agents[0].(object)
			if value(squad, "type_name") == lead.SquadAgent && value(squad, "initial_prompt") == r.lock {
				return uuid(value(squad, "conversation_id"))
			}
		}
	}
	return "", vocab.NewError("lead", "INVALID_LEAD_CONTACT", "AGY did not contact the requested squad.")
}

type stream struct {
	request  request
	expected string
	bind     func(session, recipient string) error
	reply    lead.LeadReply
	result   object
}

func (s *stream) addUsage(usage object) {
	for _, field := range usage {
		count, isInt := field.Value.(int)
		if !isInt {
			continue
		}
		found := false
		for i, item := range s.reply.Usage {
			if item.Name == field.Key {
				s.reply.Usage[i].Count += count
				found = true
				break
			}
		}
		if !found {
			s.reply.Usage = append(s.reply.Usage, lead.UsageEntry{Name: field.Key, Count: count})
		}
	}
}

func (s *stream) consume(line []byte) error {
	decoded, err := jsonstrict.DecodeOrdered(line)
	if err != nil {
		return err
	}
	event, ok := decoded.(object)
	if !ok || get(event, "event") == nil {
		return errors.New("'event'")
	}
	switch value(event, "event") {
	case "init":
		session, err := uuid(value(event, "conversation_id"))
		if err != nil {
			return err
		}
		if value(child(event, "init"), "agent") != lead.RelayAgent || (s.expected != "" && session != s.expected) {
			return vocab.NewError("lead", "RELAY_SESSION_MISMATCH", "")
		}
		s.reply.Conversation = session
	case "step_update":
		step := child(event, "step_update")
		if step == nil {
			return errors.New("'step_update'")
		}
		if value(step, "state") != "DONE" || value(step, "conversation_id") != s.reply.Conversation {
			return nil
		}
		s.addUsage(child(step, "usage"))
		if tool := value(step, "tool_name"); tool != "" {
			if s.reply.Recipient != "" || s.reply.Conversation == "" {
				return vocab.NewError("lead", "UNEXPECTED_RELAY_TOOL", tool)
			}
			recipient, err := s.request.contact(step)
			if err != nil {
				return err
			}
			s.reply.Recipient = recipient
			return s.bind(s.reply.Conversation, recipient)
		}
	case "result":
		s.result = child(event, "result")
		if s.result == nil {
			return errors.New("'result'")
		}
	}
	return nil
}

func (s *stream) finish(status error, stderr string) (lead.LeadReply, error) {
	if status != nil || value(s.result, "status") != "SUCCESS" {
		detail := strings.TrimSpace(stderr)
		if detail == "" {
			detail = "AGY did not return a successful result."
		}
		return lead.LeadReply{}, vocab.NewError("lead", "AGY_FAILED", detail)
	}
	response := value(s.result, "response")
	if s.reply.Recipient == "" || value(s.result, "conversation_id") != s.reply.Conversation {
		return lead.LeadReply{}, vocab.NewError("lead", "LEAD_NOT_CONTACTED", textbudget.ClipUTF8(response, diagnosticBytes))
	}
	if _, ok := get(s.result, "response").(string); !ok {
		return lead.LeadReply{}, fmt.Errorf("'response'")
	}
	text, err := report(response)
	s.reply.ReportJSON = text
	return s.reply, err
}
