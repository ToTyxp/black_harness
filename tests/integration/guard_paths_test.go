package integration

import "testing"

func TestGuardPathsHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestGuardPathsHandoff")
}
