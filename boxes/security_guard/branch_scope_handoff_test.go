package securityguard_test

import (
	"os"
	"path/filepath"
	"testing"

	securityguard "bbx-go/boxes/security_guard"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/pathrules"
)

func TestGuardScopeHandoff(t *testing.T) {
	root := t.TempDir()
	allowed, err := pathrules.CompileScope([]string{"src/**"}, true)
	if err != nil {
		t.Fatal(err)
	}
	scope := securityguard.BranchWriteScope{Role: guard.RoleDeputy, Allowed: allowed}
	src := filepath.Join(root, "src")
	if err = os.Mkdir(src, 0700); err != nil {
		t.Fatal(err)
	}
	if err = os.Mkdir(filepath.Join(root, "other"), 0700); err != nil {
		t.Fatal(err)
	}
	if err = os.Symlink("../other", filepath.Join(src, "alias")); err != nil {
		t.Fatal(err)
	}
	if reason, err := scope.Denial(src+"/file", root, false); err != nil || reason != "" {
		t.Fatal(reason, err)
	}
	if reason, err := scope.Denial(src+"/alias/file", root, false); err != nil || reason != "Command writes outside the delegated scope." {
		t.Fatal(reason, err)
	}
}
