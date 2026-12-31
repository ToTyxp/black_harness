package worktree_occ

import (
	"os"
	"path/filepath"
	"testing"
)

func TestOCCCowPortContract(t *testing.T) {
	e, repo := engineRepo(t)
	data, err := ReadJSON("../../tests/fixtures/occcowport.json")
	stateMust(t, err)
	want := rowMap(data["cases"].([]any)[0])
	inside := rowMap(want["during"])
	cow, release, err := e.CreateCowSandbox(repo)
	stateMust(t, err)
	dir, readErr := os.Stat(cow.Checkout)
	original, origErr := os.Stat(repo)
	stopErr := cow.MarkStopped()
	closeErr := release()
	stateMust(t, readErr)
	stateMust(t, origErr)
	stateMust(t, stopErr)
	stateMust(t, closeErr)
	if dir.IsDir() != inside["directory"] || !os.SameFile(original, dir) != inside["distinct"] {
		t.Fatal(cow.Checkout)
	}
	_, err = os.Stat(cow.Checkout)
	if err != nil && !os.IsNotExist(err) {
		t.Fatal(err)
	}
	if (err == nil) != want["after"] {
		t.Fatal("unexpected lifetime", cow.Checkout)
	}
	if _, _, err = e.CreateCowSandbox(filepath.Join(repo, "missing")); err == nil {
		t.Fatal("opened nonexistent checkout")
	}
}
