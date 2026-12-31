package integration

import "testing"

func TestGuardSubmitHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardSubmitHandoff")
}
