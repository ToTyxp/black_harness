package vocab_test

import (
	"math"
	"strconv"
	"strings"
	"testing"

	"bbx-go/vocab"
)

func protocolInteger(t *testing.T, raw string) vocab.Integer {
	t.Helper()
	value, err := vocab.ParseInteger(raw)
	if err != nil {
		t.Fatalf("parse %.24q: %v", raw, err)
	}
	return value
}

func TestIntegerOrdering(t *testing.T) {
	largest := strings.Repeat("9", vocab.MaxIntegerDigits)
	texts := []string{"-" + largest, "-9223372036854775809", "-9223372036854775808", "-100", "-12", "-11", "-1", "0", "1", "11", "12", "100", "9007199254740993", "9223372036854775807", "9223372036854775808", "18446744073709551616", largest}
	values := make([]vocab.Integer, len(texts))
	for i, text := range texts {
		values[i] = protocolInteger(t, text)
	}
	for i, left := range values {
		for j, right := range values {
			order := left.Compare(right)
			if (i < j) != (order < 0) || (i == j) != (order == 0) || (i == j) != (left == right) || left.Min(right) != values[min(i, j)] {
				t.Fatalf("ordering at %d and %d: %d", i, j, order)
			}
		}
	}
	if protocolInteger(t, "-0") != (vocab.Integer{}) || vocab.IntegerOf(0) != (vocab.Integer{}) {
		t.Fatal("zero is not canonical")
	}
	for _, n := range []int{math.MinInt, -1, 0, 1, math.MaxInt} {
		value := vocab.IntegerOf(n)
		if got, ok := value.Int(); !ok || got != n || value.String() != strconv.Itoa(n) || protocolInteger(t, strconv.Itoa(n)) != value {
			t.Errorf("native integer %d lost", n)
		}
	}
	for _, raw := range []string{"9223372036854775808", "-9223372036854775809", largest} {
		if n, ok := protocolInteger(t, raw).Int(); ok || n != 0 {
			t.Errorf("overflow not reported for %.24s: %d, %t", raw, n, ok)
		}
	}
}

func TestIntegerRemainingBudget(t *testing.T) {
	cap := vocab.IntegerOf(4)
	limit := protocolInteger(t, "1"+strings.Repeat("0", vocab.MaxIntegerDigits-1))
	before := limit
	remaining := limit.SubInt(1)
	if remaining.String() != strings.Repeat("9", vocab.MaxIntegerDigits-1) || limit != before || limit.SubInt(0) != limit {
		t.Fatal("decimal borrow or copy corrupted a budget")
	}
	if remaining.Min(cap) != cap || cap.Min(remaining) != cap || cap.SubInt(4) != (vocab.Integer{}) {
		t.Fatal("finite slot limit or exact exhaustion")
	}
	got := protocolInteger(t, "9223372036854775808").SubInt(1)
	if got.String() != "9223372036854775807" {
		t.Fatalf("remaining: %s", got)
	}
}

func TestIntegerTokenErrorsAreAtomic(t *testing.T) {
	n := protocolInteger(t, "-1")
	previous := n
	if err := n.UnmarshalJSON([]byte("9007199254740993")); err != nil || n.String() != "9007199254740993" || previous.String() != "-1" {
		t.Fatal("mutation through copy", err)
	}
	encoded, err := n.MarshalJSON()
	if err != nil || string(encoded) != n.String() {
		t.Fatal("lost integer", err)
	}
	encoded[0] = '1'
	if n.String() != "9007199254740993" {
		t.Fatal("encoded bytes alias the value")
	}
	for _, token := range []string{"", "-", "-00", "01", "+1", " 1", "1 ", "_1", "１", "9.0", "-0e3", "false", "null", "\"1\"", "NaN", strings.Repeat("9", vocab.MaxIntegerDigits+1)} {
		if err := n.UnmarshalJSON([]byte(token)); err == nil || n.String() != "9007199254740993" {
			t.Fatalf("invalid token %.20q changed integer", token)
		}
	}
}

func TestIntegerCumulativeCharging(t *testing.T) {
	for _, tc := range []struct {
		initial string
		delta   int
		want    string
	}{
		{"9223372036854775807", 1, "9223372036854775808"},
		{"9223372036854775808", 1, "9223372036854775809"},
		{"-9223372036854775808", -1, "-9223372036854775809"},
		{"-1", 0, "-1"}, {"-1", 1, "0"}, {"-1", -1, "-2"},
		{"9", math.MinInt, strconv.Itoa(math.MinInt + 9)},
	} {
		start := protocolInteger(t, tc.initial)
		charged := start.AddInt(tc.delta)
		if charged.String() != tc.want || charged.Sub(vocab.IntegerOf(tc.delta)) != start || start.String() != tc.initial {
			t.Errorf("charge %s + %d: %s", start, tc.delta, charged)
		}
	}
	x := protocolInteger(t, "9223372036854775809")
	used := protocolInteger(t, "9223372036854775807")
	if got := x.Sub(used); got != vocab.IntegerOf(2) || got.Min(vocab.IntegerOf(1)) != vocab.IntegerOf(1) {
		t.Errorf("remaining=%s", got)
	}
	if used.Sub(x) != vocab.IntegerOf(-2) || x.Sub(x) != (vocab.Integer{}) {
		t.Fatal("signed subtraction lost")
	}
}

func TestIntegerEncodingBoundary(t *testing.T) {
	digits := strings.Repeat("9", vocab.MaxIntegerDigits)
	positive := protocolInteger(t, digits)
	negative := protocolInteger(t, "-"+digits)
	for _, x := range []vocab.Integer{positive.AddInt(1), negative.AddInt(-1), positive.Sub(negative), negative.Sub(positive)} {
		if x.Compare(positive) <= 0 && x.Compare(negative) >= 0 {
			t.Fatal("arithmetic was clamped")
		}
		if n, ok := x.Int(); ok || n != 0 {
			t.Fatal("overflow reported as machine value")
		}
		if data, err := x.MarshalJSON(); err == nil || data != nil || !strings.Contains(err.Error(), "digits) for integer string conversion; use sys.set_int_max_str_digits()") {
			t.Errorf("unexpected output len %d error %v", len(data), err)
		}
	}
	after := positive.AddInt(1).AddInt(-1)
	if raw, err := after.MarshalJSON(); err != nil || string(raw) != digits || after != positive {
		t.Fatal("intermediate overflow corrupted final value")
	}
}
