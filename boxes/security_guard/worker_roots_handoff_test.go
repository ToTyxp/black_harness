package securityguard_test

import (
	"os"
	"path/filepath"
	"testing"

	securityguard "bbx-go/boxes/security_guard"
	"bbx-go/vocab"
)

func TestWorkerRootsHandoff(t *testing.T) {
	home := t.TempDir()
	config := filepath.Join(home, "cfg")
	alias, target := filepath.Join(home, "alias"), filepath.Join(home, "private")
	if err := os.Mkdir(config, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(target, alias); err != nil {
		t.Fatal(err)
	}
	before, err := securityguard.WorkerSeatbeltDeniedPaths(&config, &home)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(config, vocab.ApprovalPolicyFilename), []byte(`{"deny_roots":["~/alias","relative"]}`), 0600); err != nil {
		t.Fatal(err)
	}
	after, err := securityguard.WorkerSeatbeltDeniedPaths(&config, &home)
	if err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{alias, target} {
		if _, ok := after[name]; !ok {
			t.Errorf("missing alias %s", name)
		}
		if _, ok := before[name]; ok {
			t.Errorf("earlier result changed: %s", name)
		}
	}
	if len(after) != len(before)+2 {
		t.Fatal("relative path incorrectly bound to pool")
	}
}
