package integration

import "testing"

func TestProtectedProfilesHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestProtectedProfilesHandoff")
}
