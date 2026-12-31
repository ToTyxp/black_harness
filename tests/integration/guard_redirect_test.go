package integration

import "testing"

func TestGuardRedirectHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardRedirectHandoff")
}
