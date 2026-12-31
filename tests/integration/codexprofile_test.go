package integration

import (
	"bbx-go/assembly/codexproject"
	"bbx-go/contracts/primitives/jsonstrict"
	"os"
	"path/filepath"
	"testing"
)

func TestCodexHookProfileOwnership(t *testing.T) {
	repo := t.TempDir()
	current := filepath.Join(repo, "release", "current")
	groups := codexproject.ProjectHooks(repo, current)
	hooks := map[string]any{}
	for event, group := range groups {
		hooks[event] = []any{group}
	}
	data, err := jsonstrict.Marshal(map[string]any{"hooks": hooks})
	if err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(repo, codexproject.Hooks)
	for _, p := range []string{filepath.Dir(file), filepath.Join(repo, ".git"), filepath.Join(repo, "nested")} {
		if err := os.Mkdir(p, 0700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(file, data, 0600); err != nil {
		t.Fatal(err)
	}
	nested := filepath.Join(repo, "nested")
	if !codexproject.IsEnabled(repo, current) || !codexproject.MainCheckout(repo, nested) || codexproject.IsEnabled(repo, repo) {
		t.Fatal("wrong profile ownership")
	}
	if err := os.WriteFile(filepath.Join(nested, ".git"), []byte("gitdir: elsewhere"), 0600); err != nil {
		t.Fatal(err)
	}
	if codexproject.MainCheckout(repo, nested) {
		t.Fatal("crossed another checkout")
	}
}
