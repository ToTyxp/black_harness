package securityguard_test

import (
	"os"
	"path/filepath"
	"testing"

	securityguard "bbx-go/boxes/security_guard"
	"bbx-go/contracts/ports/guard"
)

func TestGuardDirectoryHandoff(t *testing.T) {
	dir := t.TempDir()
	folder := filepath.Join(dir, "source")
	if err := os.Mkdir(folder, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(folder+"/config", nil, 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("config", folder+"/link"); err != nil {
		t.Fatal(err)
	}
	lock := guard.NewSubagentLock(guard.RoleSquadLead)
	lock.Protect = []string{"target/config"}
	scope := securityguard.BranchWriteScope{Role: lock.Role, Protect: lock.Protect}
	p := securityguard.ProtectedPaths{}
	if reason, err := p.DirectoryDenial(folder, dir, scope, false, dir+"/target", false); err != nil || reason != "Command writes to a path protected by the branch lock." {
		t.Fatal(reason, err)
	}
	if reason, err := p.DirectoryDenial(folder, dir, scope, false, dir+"/other", false); err != nil || reason != "" {
		t.Fatal(reason, err)
	}
}
