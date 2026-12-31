package cli

import (
	"math"
	"strconv"
	"strings"
	"unicode"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

// OptionalText preserves explicit empty values. The parser owns argument types.
func OptionalText(args grammar.Namespace, name string) *string {
	value, ok := args.Values[name].(string)
	if !ok {
		return nil
	}
	return &value
}
func Text(args grammar.Namespace, name string) string { v, _ := args.Values[name].(string); return v }
func Flag(args grammar.Namespace, name string) bool   { v, _ := args.Values[name].(bool); return v }

// Decimal arguments accept Unicode decimal digits and separators between
// digits, just like the original public command parser.
func decimal(raw any) string {
	s, _ := raw.(string)
	s = strings.Map(func(r rune) rune {
		if r < 128 || !unicode.IsDigit(r) {
			return r
		}
		first := r
		for unicode.IsDigit(first - 1) {
			first--
		}
		return '0' + (r-first)%10
	}, strings.TrimSpace(s))
	for i, c := range s {
		if c == '_' && (i == 0 || i+1 == len(s) || !asciiDigit(s[i-1]) || !asciiDigit(s[i+1])) {
			return ""
		}
	}
	return strings.ReplaceAll(s, "_", "")
}
func asciiDigit(c byte) bool { return '0' <= c && c <= '9' }

// Count digits before discarding leading zeros. The command syntax accepts
// a leading plus and digit separators, while the port carries one exact value.
func PositiveLimit(raw any, flag string) (*vocab.Integer, error) {
	if raw == nil {
		return nil, nil
	}
	s := strings.TrimPrefix(decimal(raw), "+")
	n, err := vocab.ParseInteger(strings.TrimLeft(s, "0"))
	if err != nil || n.Compare(vocab.Integer{}) <= 0 || len(s) > vocab.MaxIntegerDigits {
		e := vocab.NewError("cli", "INVALID_ARGUMENTS", flag+" requires a positive integer")
		e.ExitCode = 2
		return nil, e
	}
	return &n, nil
}
func Deadline(raw any) (*float64, error) {
	if raw == nil {
		return nil, nil
	}
	s := decimal(raw)
	value, err := strconv.ParseFloat(s, 64)
	if err != nil || !(value > 0) || math.IsInf(value, 0) || strings.ContainsAny(s, "xX") {
		e := vocab.NewError("cli", "INVALID_ARGUMENTS", "--deadline-ts requires a positive finite timestamp")
		e.ExitCode = 2
		return nil, e
	}
	return &value, nil
}
func AttemptLimit(rt *container.RuntimeContainer, args grammar.Namespace, contract worktree.BranchContract, requested *vocab.Integer, fallback int) (vocab.Integer, error) {
	limit := vocab.IntegerOf(fallback)
	if requested != nil {
		limit = *requested
	} else if contract.MaxAttempts != nil {
		limit = limit.Min(*contract.MaxAttempts)
	}
	return limit, rt.OCC.CheckBudget(contract, OptionalText(args, "model"), OptionalText(args, "effort"), limit)
}
