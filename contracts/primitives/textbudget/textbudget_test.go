package textbudget

import (
	"encoding/hex"
	"encoding/json"
	"os"
	"strings"
	"testing"
	"unicode/utf8"
)

func TestTextBudgetContract(t *testing.T) {
	raw, err := os.ReadFile("../../../tests/fixtures/textbudget.json")
	if err != nil {
		t.Fatal(err)
	}
	var contract struct {
		Cases []struct {
			Raw, Clip, Edges, Stream, Error string
			Limit, Size, Lines              int
		}
	}
	if err := json.Unmarshal(raw, &contract); err != nil || len(contract.Cases) == 0 {
		t.Fatalf("invalid text fixture: %v", err)
	}
	for i, c := range contract.Cases {
		data, err := hex.DecodeString(c.Raw)
		if err != nil {
			t.Fatal(err)
		}
		if got := ClipUTF8(data, c.Limit); got != c.Clip {
			t.Errorf("case %d clip %q want %q", i, got, c.Clip)
		}
		b, err := NewHeadTailBytesBuffer(c.Limit)
		if c.Error != "" {
			if b != nil || err == nil || err.Error() != c.Error {
				t.Errorf("case %d error %v want %q", i, err, c.Error)
			}
			continue
		}
		if err != nil {
			t.Fatal(err)
		}
		b.Feed(nil)
		for j := range data {
			b.Feed(data[j : j+1])
			if len(b.head) > c.Limit || len(b.tail) > c.Limit {
				t.Fatalf("case %d exceeded budget", i)
			}
		}
		if b.Size() != c.Size || b.Lines() != c.Lines || b.Text() != c.Stream {
			t.Errorf("case %d stream %d bytes %d lines %q, want %d, %d, %q", i, b.Size(), b.Lines(), b.Text(), c.Size, c.Lines, c.Stream)
		}
		n := min(c.Limit, len(data))
		if got := ClipUTF8Edges(data[:n], data[len(data)-n:], c.Size, c.Lines, c.Limit); got != c.Edges {
			t.Errorf("case %d edges %q want %q", i, got, c.Edges)
		}
	}
}

func TestUTF8Boundaries(t *testing.T) {
	body := strings.Repeat("头🙂\n", 100) + "尾"
	for limit := 0; limit <= len(body); limit++ {
		got := ClipUTF8(body, limit)
		if len(got) > limit || !utf8.ValidString(got) || strings.ContainsRune(got, utf8.RuneError) {
			t.Errorf("%d invalid preview %q", limit, got)
		}
		if limit == len(body) && got != body {
			t.Fatal("full preview changed")
		}
	}
}
