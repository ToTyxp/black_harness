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

// The baseline limits decimal conversion before removing leading zeros.
const decimalDigitLimit = 4300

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

func PositiveLimit(raw any, flag string) (*int, error) {
	if raw == nil {
		return nil, nil
	}
	s := decimal(raw)
	n, err := strconv.Atoi(s)
	if err != nil || n <= 0 || len(strings.TrimPrefix(s, "+")) > decimalDigitLimit {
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
func AttemptLimit(rt *container.RuntimeContainer, args grammar.Namespace, contract worktree.BranchContract, requested *int, fallback int) (int, error) {
	limit := fallback
	if requested != nil {
		limit = *requested
	} else if contract.MaxAttempts != nil {
		limit = min(limit, *contract.MaxAttempts)
	}
	return limit, rt.OCC.CheckBudget(contract, OptionalText(args, "model"), OptionalText(args, "effort"), limit)
}
