package coverage_test

import (
	"strings"
	"testing"

	"bbx-go/internal/check/coverage"
)

func TestCheck(t *testing.T) {
	const (
		file   = "bbx-go/x/x.go"
		next   = "bbx-go/x/y.go"
		header = "mode: set\n"
		hit    = file + ":1.2,3.1 2999 1\n"
		other  = next + ":1.1,1.2 1 1\n"
		empty  = file + ":4.1,4.2 0 0\n"
	)
	one := []string{file}
	two := []string{file, next}
	for _, tc := range []struct {
		name, profile string
		files         []string
		wantError     string
	}{
		{"all hit", header + hit + empty + other, two, ""},
		{"empty case", header + hit + file + ":28.50,28.50 0 1\n", one, ""},
		{"count", "mode: count\n" + file + ":1.2,1.5 1 42", one, ""},
		{"atomic", "mode: atomic\nC:/a b.go:1.2,1.3 1 2\n", []string{"C:/a b.go"}, ""},
		{"rounded to 100", header + hit + file + ":5.1,5.3 1 0\n", one, file + ":5.1,5.3: 1 uncovered"},
		{"empty report", "", one, "header"},
		{"wrong mode", "mode: other\n" + hit, one, "header"},
		{"empty body", header, one, "line 2"},
		{"empty inventory", header + hit, nil, "inventory"},
		{"empty denominator", header + empty, one, "no measurable"},
		{"missing file", header + hit, two, next + ": no measurable"},
		{"unexpected file", header + hit + other, one, next + ": unexpected"},
		{"duplicate block", header + hit + hit, one, "duplicate"},
		{"malformed", header + hit + "broken", one, "line 3"},
		{"blank line", header + hit + "\n", one, "line 3"},
		{"negative count", header + file + ":1.1,1.2 1 -1", one, "line 2"},
		{"negative statements", header + file + ":1.1,1.2 -1 1", one, "line 2"},
		{"overflow", header + file + ":1.1,1.2 18446744073709551616 1", one, "invalid coverage value"},
		{"set count", header + file + ":1.1,1.2 1 2", one, "invalid or duplicate"},
		{"backward", header + file + ":2.1,1.2 1 1", one, "invalid or duplicate"},
		{"zero column", header + file + ":1.0,1.2 1 1", one, "line 2"},
		{"zero span", header + file + ":1.1,1.1 1 1", one, "invalid or duplicate"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			err := coverage.Check([]byte(tc.profile), tc.files)
			if tc.wantError == "" {
				if err != nil {
					t.Fatal(err)
				}
			} else if err == nil || !strings.Contains(err.Error(), tc.wantError) {
				t.Fatalf("Check() = %v, want error containing %q", err, tc.wantError)
			}
		})
	}
}
