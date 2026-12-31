package securityguard_test

import (
	"os"
	"path/filepath"
	"testing"

	securityguard "bbx-go/boxes/security_guard"
	"bbx-go/contracts/ports/worktree"
)

func TestGuardTraversalHandoff(t *testing.T) {
	repo := t.TempDir()
	archive := filepath.Join(repo, worktree.ReviewArchiveDir)
	if err := os.Mkdir(archive, 0700); err != nil {
		t.Fatal(err)
	}
	alias := filepath.Join(repo, "alias")
	if err := os.Symlink(archive, alias); err != nil {
		t.Fatal(err)
	}
	if found, err := securityguard.TouchesReviewArchive(alias + "/future"); err != nil || !found {
		t.Fatal(found, err)
	}
	if found, err := securityguard.TouchesReviewArchive(repo + "/future"); err != nil || found {
		t.Fatal(found, err)
	}
}
