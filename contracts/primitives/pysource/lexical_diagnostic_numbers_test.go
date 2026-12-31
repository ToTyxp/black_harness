package pysource_test

import (
	"testing"

	"bbx-go/contracts/primitives/pysource"
)

func TestLexicalNumberDiagnostics(t *testing.T) {
	for _, tc := range []struct{ literal, reason string }{
		{"01", "leading zeros in decimal integer literals are not permitted; use an 0o prefix for octal integers"},
		{"0_1", "leading zeros in decimal integer literals are not permitted; use an 0o prefix for octal integers"},
		{"01_", "invalid decimal literal"},
		{"1._", "invalid decimal literal"},
		{"1e+", "invalid decimal literal"},
		{"1.2.3", "invalid syntax"},
		{"0x_", "invalid hexadecimal literal"},
		{"0x1h", "invalid hexadecimal literal"},
		{"0b_3", "invalid digit '3' in binary literal"},
		{"0b102", "invalid digit '2' in binary literal"},
		{"0b1_2", "invalid digit '2' in binary literal"},
		{"0o78", "invalid digit '8' in octal literal"},
		{"0bA", "invalid binary literal"},
		{"0o7z", "invalid octal literal"},
		{"3_2j4", "invalid imaginary literal"},
		{"4π", "invalid syntax"},
	} {
		checkLexicalDiagnostic(t, "val = "+tc.literal, 1, tc.reason)
	}
	for _, literal := range []string{"0_00", "012.03", "0123j", "0x_FF", "0b_1", "0o_7"} {
		if err := pysource.CheckPythonSyntaxBatch(map[string][]byte{"src/edge.py": []byte("val = " + literal)}); err != nil {
			t.Errorf("%s: %v", literal, err)
		}
	}
}
