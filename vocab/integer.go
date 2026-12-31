package vocab

import (
	"cmp"
	"fmt"
	"math/big"
	"strconv"
	"strings"
)

// MaxIntegerDigits is the decimal conversion limit of the reference JSON
// runtime. The sign is not a digit.
const MaxIntegerDigits = 4300

// Integer is an immutable, comparable protocol integer. Its zero value is 0.
// Copies share no mutable arithmetic storage.
type Integer struct{ decimal string }

func IntegerOf(n int) Integer {
	if n == 0 {
		return Integer{}
	}
	return Integer{strconv.Itoa(n)}
}

// ParseInteger accepts one JSON integer token. Normalize CLI-specific spelling
// in the CLI before calling this function.
func ParseInteger(text string) (Integer, error) {
	digits := strings.TrimPrefix(text, "-")
	if digits == "" || len(digits) > 1 && digits[0] == '0' {
		return Integer{}, fmt.Errorf("expected JSON integer")
	}
	for i := range len(digits) {
		if digits[i] < '0' || digits[i] > '9' {
			return Integer{}, fmt.Errorf("expected JSON integer")
		}
	}
	if len(digits) > MaxIntegerDigits {
		return Integer{}, fmt.Errorf("Exceeds the limit (%d digits) for integer string conversion: value has %d digits; use sys.set_int_max_str_digits() to increase the limit", MaxIntegerDigits, len(digits))
	}
	if digits == "0" {
		return Integer{}, nil
	}
	return Integer{text}, nil
}

func (x Integer) String() string {
	if x.decimal == "" {
		return "0"
	}
	return x.decimal
}

// Int succeeds only when the complete value fits in a machine int.
func (x Integer) Int() (int, bool) {
	n, err := strconv.Atoi(x.String())
	if err != nil {
		return 0, false
	}
	return n, true
}

func (x Integer) Compare(y Integer) int {
	a, b := x.String(), y.String()
	if a[0] == '-' && b[0] != '-' {
		return -1
	}
	if a[0] != '-' && b[0] == '-' {
		return 1
	}
	order := cmp.Or(cmp.Compare(len(a), len(b)), strings.Compare(a, b))
	if a[0] == '-' {
		return -order
	}
	return order
}

func (x Integer) Min(y Integer) Integer {
	if x.Compare(y) < 0 {
		return x
	}
	return y
}

// Arithmetic may cross the decimal conversion boundary temporarily.
// Every operation owns its scratch integers, never mutating the operands.
func (x Integer) arithmeticValue() *big.Int {
	var n big.Int
	n.SetString(x.String(), 10)
	return &n
}

func arithmeticResult(n *big.Int) Integer {
	if n.Sign() == 0 {
		return Integer{}
	}
	return Integer{n.String()}
}

func (x Integer) AddInt(delta int) Integer {
	n := x.arithmeticValue()
	return arithmeticResult(n.Add(n, big.NewInt(int64(delta))))
}

func (x Integer) Sub(y Integer) Integer {
	n := x.arithmeticValue()
	return arithmeticResult(n.Sub(n, y.arithmeticValue()))
}

func (x Integer) SubInt(used int) Integer { return x.Sub(IntegerOf(used)) }

// CheckIntegerEncoding limits the width of an already valid integer token.
// A computed intermediate value has no such limit until it is serialized.
func CheckIntegerEncoding(token string) error {
	if len(strings.TrimPrefix(token, "-")) > MaxIntegerDigits {
		return fmt.Errorf("Exceeds the limit (%d digits) for integer string conversion; use sys.set_int_max_str_digits() to increase the limit", MaxIntegerDigits)
	}
	return nil
}

func (x Integer) MarshalJSON() ([]byte, error) {
	text := x.String()
	if err := CheckIntegerEncoding(text); err != nil {
		return nil, err
	}
	return []byte(text), nil
}

func (x *Integer) UnmarshalJSON(data []byte) error {
	n, err := ParseInteger(string(data))
	if err == nil {
		*x = n
	}
	return err
}
