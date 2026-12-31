package container

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestHookSessionContract(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	brain := filepath.Join(home, ".gemini", "antigravity", "brain")
	if AGYBrainDir() != brain || FindAGYSession("missing") != "" {
		t.Fatalf("unexpected brain %q", AGYBrainDir())
	}
	if err := os.MkdirAll(filepath.Join(brain, "active-1"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("active-1", filepath.Join(brain, "soft")); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(brain, "plain"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	if FindAGYSession(brain+"/.private") != "" {
		t.Fatal("invalid basename")
	}
	data, err := os.ReadFile("../../tests/fixtures/hooksession.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Raw, Found string
			Valid      bool
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatalf("session cases: %v", err)
	}
	for _, c := range fixture.Cases {
		input := strings.ReplaceAll(c.Raw, "$HOME", home)
		want := strings.ReplaceAll(c.Found, "$HOME", home)
		if got := FindAGYSession(input); got != want || IsAGYSessionID(input) != c.Valid {
			t.Errorf("%q found %q want %q valid %v", input, got, want, c.Valid)
		}
	}
}
