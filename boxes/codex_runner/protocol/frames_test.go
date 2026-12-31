package protocol

import (
	"bufio"
	"encoding/json"
	"errors"
	"io"
	"reflect"
	"strings"
	"testing"
	"testing/iotest"

	"bbx-go/contracts/primitives/jsonstrict"
)

func projectLine(input string) (Message, error) {
	return readFrame(bufio.NewReaderSize(strings.NewReader(input), 16), 1)
}

func TestCodexFramesContract(t *testing.T) {
	var fixture struct {
		Cases []struct {
			Line       string
			Projection Message
		}
	}
	if err := json.Unmarshal(fixtureData(t, "codexframes"), &fixture); err != nil {
		t.Fatal(err)
	}
	if len(fixture.Cases) == 0 {
		t.Fatal("empty frame fixtures")
	}
	for _, c := range fixture.Cases {
		for i := 0; i <= len(c.Line); i++ {
			got, err := project([]byte(c.Line[:i]), bufio.NewReaderSize(strings.NewReader(c.Line[i:]+"\n"), 16))
			if err != nil {
				t.Fatalf("split %d: %v", i, err)
			}
			raw, err := jsonstrict.Marshal(got)
			if err != nil {
				t.Fatal(err)
			}
			var projected Message
			if err = json.Unmarshal(raw, &projected); err != nil || !reflect.DeepEqual(projected, c.Projection) {
				t.Fatalf("split %d: %v want %v, err=%v", i, projected, c.Projection, err)
			}
		}
	}
}

func TestOversizedSiblingFrames(t *testing.T) {
	large := strings.Repeat("x", MessageLimit+chunkSize)
	src := io.MultiReader(strings.NewReader(`{"id":1,"result":{"body":"`), strings.NewReader(large),
		strings.NewReader("\"}}\n{\"id\":2,\"result\":{\"body\":\""), strings.NewReader(large),
		strings.NewReader("\"}}\n{\"id\":3,\"result\":{\"ok\":true}}\n"))
	stream := bufio.NewReaderSize(src, chunkSize)
	for i := 1; i <= 3; i++ {
		msg, err := ReadFrame(stream)
		want := Message{"id": i, "result": Message{}, "_oversized": true}
		if i == 3 {
			want = Message{"id": i, "result": Message{"ok": true}}
		}
		if err != nil || !reflect.DeepEqual(msg, want) {
			t.Fatalf("sibling %d: %v %v", i, msg, err)
		}
	}
	if _, err := ReadFrame(stream); err != io.EOF {
		t.Fatalf("end %v", err)
	}
}

func TestProjectionLimits(t *testing.T) {
	raw := strings.Repeat("x", tokenLimit)
	input := " { \"error\" : { \"message\" : \"" + raw + "\" }, \"" + raw + "\": 1, \"params\":{\"item\":{\"receiverThreadIds\":[\"a\", \"b\"]}}, \"ignored\": [ {},[],123,\"\\u0041\\\\\\t\\\"\" ] } \r\n"
	msg, err := projectLine(input)
	if err != nil || ErrorPayload(msg["error"]).(Message)["message"] != "Oversized app-server error" || len(msg) != 3 {
		t.Fatalf("bounded message: %v %v", msg, err)
	}
	for _, bad := range []string{
		`[]`, `{}{}`, `{"a":1,}`, `{"a":[}`, `{"a":[1}`, `{"a":01}`, `{"id":0,"id":1}`, `{"a" 0}`, `{"a":1]`,
		`{"key\q":1}`, `{"\ud800":1}`, `{"x":"\u12xz"}`, `{"x":"\ud800"}`, `{"x":"partial`, `{"x":"` + "\x00" + `"}`, `{"x":"` + "\xff" + `"}`,
		`{"x":` + raw + "x}", `{"x":"` + raw + `\q"}`, `{"method":"` + raw + `"}`,
		`{"params":{"item":{"receiverThreadIds":[1]}}}`, `{"params":{"item":{"receiverThreadIds":["` + raw + `"]}}}`,
		`{"params":{"item":{"receiverThreadIds":[` + strings.Repeat(`"x",`, 256) + `"x"]}}}`,
		`{"method":"` + raw[2:] + `","id":"` + raw[2:] + `"}`, `{"x":` + strings.Repeat("[", nestingLimit) + strings.Repeat("]", nestingLimit) + "}",
	} {
		if _, err := projectLine(bad + "\n"); err == nil {
			t.Errorf("accepted malformed frame %.50q", bad)
		}
	}
}

func TestStreamFailures(t *testing.T) {
	for _, tt := range []struct {
		text  string
		limit int
		want  string
	}{
		{"{}", 10, "Truncated frame"}, {"{}", 1, "Truncated oversized frame"}, {`{"x":"` + strings.Repeat("a", 55), 1, "Truncated oversized frame"},
	} {
		if _, err := readFrame(bufio.NewReaderSize(strings.NewReader(tt.text), 16), tt.limit); err == nil || err.Error() != tt.want {
			t.Errorf("want %s, got %v", tt.want, err)
		}
	}
	fail := errors.New("reader failed")
	if _, err := ReadFrame(bufio.NewReader(iotest.ErrReader(fail))); !errors.Is(err, fail) {
		t.Fatalf("stream error %v", err)
	}
	if _, err := project([]byte(`{"id":"`), bufio.NewReader(iotest.ErrReader(fail))); !errors.Is(err, fail) {
		t.Fatalf("tail error %v", err)
	}
}

func TestOrderedAppFrame(t *testing.T) {
	for _, bad := range []string{"[]\n", "{bad}\n", "{\"id\":1,\"id\":2}\n"} {
		if _, err := ReadFrame(bufio.NewReader(strings.NewReader(bad))); err == nil {
			t.Errorf("accepted %q", bad)
		}
	}
	const raw = `{"params":{"turn":{"error":{"message":"reason","code":12,"rate":1.0},"items":[{"error":{"ok":true}}]}},"result":{"error":{"message":"unrelated"}}}`
	frame, err := ReadFrame(bufio.NewReader(strings.NewReader(raw + "\n")))
	if err != nil {
		t.Fatal(err)
	}
	turn := frame["params"].(Message)["turn"].(Message)
	detail := turn["error"].(jsonstrict.Object)
	if len(detail) != 3 || detail[0].Key != "message" || detail[1].Key != "code" || detail[2].Value != float64(1) {
		t.Fatalf("lost diagnostic data %+v", detail)
	}
	item := turn["items"].([]any)[0].(Message)
	if item["error"].(Message)["ok"] != true || frame["result"].(Message)["error"].(Message)["message"] != "unrelated" {
		t.Fatal(frame)
	}
	ordinary, err := DecodeFrame([]byte(raw + "\n"))
	if err != nil || ordinary["params"].(Message)["turn"].(Message)["error"].(Message)["code"] != 12 {
		t.Fatal(ordinary, err)
	}
	projected, err := projectLine(raw + "\n")
	if err != nil {
		t.Fatal(err)
	}
	partial := projected["params"].(Message)["turn"].(Message)["error"].(jsonstrict.Object)
	if len(partial) != 2 || partial[0].Key != "message" || partial[1].Key != "code" {
		t.Fatal(partial)
	}
}
