// Package runtimehook defines the public host-hook receipt rules.
package runtimehook

// PublicReceiptExitCode gives the actual process exit precedence. Use zero
// when no process status is available. JSON integers must be decoded as ints.
func PublicReceiptExitCode(receipt map[string]any, processExit int) int {
	if processExit != 0 {
		return processExit
	}
	if code, ok := receipt["exit_code"].(int); ok && code != 0 {
		return code
	}
	if receipt["ok"] == true && receipt["evidence_incomplete"] != true {
		return 0
	}
	return 1
}
