package agyrelay

import (
	"errors"
	"reflect"
	"strings"
	"testing"

	"bbx-go/contracts/ports/lead"
	"bbx-go/vocab"
)

const (
	session     = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
	recipient   = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
	initLine    = `{"event":"init","conversation_id":"` + session + `","init":{"agent":"bbx-relay"}}`
	contactLine = `{"event":"step_update","step_update":{"state":"DONE","conversation_id":"` + session + `","tool_name":"invoke_subagent","subagent_info":{"subagents":[{"type_name":"bbx-squad-lead","initial_prompt":"lock","conversation_id":"` + recipient + `"}]}}}`
	resultLine  = `{"event":"result","result":{"status":"SUCCESS","conversation_id":"` + session + `","response":"{}"}}`
)

func domainCode(t *testing.T, err error, code string) *vocab.BbxError {
	t.Helper()
	var b *vocab.BbxError
	if !errors.As(err, &b) || b.Code != code {
		t.Fatalf("got %#v, want %s", err, code)
	}
	return b
}

func feed(t *testing.T, s *stream, lines ...string) {
	t.Helper()
	for _, line := range lines {
		if err := s.consume([]byte(line)); err != nil {
			t.Fatalf("consume %s: %v", line, err)
		}
	}
}

func TestRelayEvents(t *testing.T) {
	bound := 0
	s := stream{request: request{lock: "lock"}, bind: func(id, target string) error {
		if id != session || target != recipient {
			t.Fatalf("wrong contact: %s %s", id, target)
		}
		bound++
		return nil
	}}
	feed(t, &s, initLine, `{"event":"step_update","step_update":{"state":"RUNNING","usage":{"unused":50}}}`,
		`{"event":"step_update","step_update":{"state":"DONE","conversation_id":"other","usage":{"unused":3}}}`,
		`{"event":"step_update","step_update":{"state":"DONE","conversation_id":"`+session+`","usage":{"z":2,"a":3,"free":false,"weight":0.5}}}`,
		`{"event":"step_update","step_update":{"state":"DONE","conversation_id":"`+session+`","usage":{"z":5}}}`, contactLine)
	if bound != 1 {
		t.Fatal("contact not bound before result")
	}
	domainCode(t, s.consume([]byte(contactLine)), "UNEXPECTED_RELAY_TOOL")
	feed(t, &s, resultLine)
	reply, err := s.finish(nil, "")
	want := []lead.UsageEntry{{Name: "z", Count: 7}, {Name: "a", Count: 3}}
	if err != nil || reply.ReportJSON != "{}" || !reflect.DeepEqual(reply.Usage, want) || reply.Conversation != session || reply.Recipient != recipient {
		t.Fatalf("reply %#v, %v", reply, err)
	}
}

func TestSessionAndProtocolFailures(t *testing.T) {
	for _, line := range []string{`{"x":1,"x":2}`, `{"x":NaN}`, `{"x":1e999}`, "{}", `{"event":"init","conversation_id":"bad"}`, `{"event":"step_update"}`, `{"event":"result"}`} {
		if err := new(stream).consume([]byte(line)); err == nil {
			t.Errorf("accepted %s", line)
		}
	}
	s := stream{expected: recipient}
	domainCode(t, s.consume([]byte(initLine)), "RELAY_SESSION_MISMATCH")
	s.expected = ""
	domainCode(t, s.consume([]byte(strings.Replace(initLine, "bbx-relay", "other", 1))), "RELAY_SESSION_MISMATCH")
	feed(t, &s, initLine)
	domainCode(t, s.consume([]byte(contactLine)), "INVALID_LEAD_CONTACT")
	_, err := s.finish(nil, "")
	if b := domainCode(t, err, "AGY_FAILED"); b.Message != "AGY did not return a successful result." {
		t.Fatal(b.Message)
	}
	feed(t, &s, resultLine)
	_, err = s.finish(nil, "")
	domainCode(t, err, "LEAD_NOT_CONTACTED")
	s.reply.Recipient = recipient
	feed(t, &s, strings.Replace(resultLine, `,"response":"{}"`, "", 1))
	if _, err = s.finish(nil, ""); err == nil || err.Error() != "'response'" {
		t.Fatalf("missing response: %v", err)
	}
}

func TestResume(t *testing.T) {
	var got string
	s := stream{expected: session, request: request{recipient: recipient, message: "hi"}, bind: func(_, recipient string) error { got = recipient; return nil }}
	feed(t, &s, initLine)
	line := `{"event":"step_update","step_update":{"state":"DONE","conversation_id":"` + session + `","tool_name":"send_message","tool_info":{"parameters":{"Recipient":"` + recipient + `","Message":"hi"}}}}`
	domainCode(t, s.consume([]byte(strings.Replace(line, "hi", "wrong", 1))), "INVALID_LEAD_CONTACT")
	feed(t, &s, line)
	if got != recipient {
		t.Fatalf("contacted %q", got)
	}
}

func TestFinalReport(t *testing.T) {
	body := "Working...\n{\"progress\":1}\n```json\n  {\n \"z\":{\"文\":true},\"a\":1\n}\n```"
	if got, err := report(body); err != nil || got != `{"z": {"文": true}, "a": 1}` {
		t.Fatalf("report=%q err=%v", got, err)
	}
	for _, bad := range []string{body + "trailing", `{"x":1,"x":2}`, `{"x":NaN}`, `{"x":1e999}`, "[1]"} {
		_, err := report(bad)
		domainCode(t, err, "INVALID_LEAD_REPORT")
	}
}
