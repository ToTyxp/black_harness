package integration

import "testing"

func TestProtectedPathsHandoff(t *testing.T) {
	runPortTest(t, "bbx-go/boxes/security_guard", "TestProtectedPathsHandoff")
}
