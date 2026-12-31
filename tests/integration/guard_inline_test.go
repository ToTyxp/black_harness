package integration

import "testing"

func TestGuardInlineHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardInlineHandoff")
}
