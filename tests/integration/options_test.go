package integration

import (
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/cli/grammar"
)

func TestDecodeStableOperandAndStrictPayload(t *testing.T) {
	root := t.TempDir()
	alias := filepath.Join(root, "linked")
	if err := os.Symlink(root, alias); err != nil {
		t.Fatal(err)
	}
	parsed, err := grammar.Parse([]string{"bbx", "lead", alias, "--branch=feat/test", "--tier=flash"})
	if err != nil {
		t.Fatal(err)
	}
	decoded, err := grammar.DecodeNamespace(parsed)
	if err != nil {
		t.Fatal(err)
	}
	target, err := filepath.EvalSymlinks(root)
	if err != nil {
		t.Fatal(err)
	}
	if parsed.Values["repo"] != alias || decoded.Values["repo"] != target || decoded.Values["lead_repo"] != target {
		t.Fatalf("original repo %v, decoded %+v, expected %s", parsed.Values["repo"], decoded.Values, target)
	}
	for _, c := range []struct{ arg, want string }{
		{`--slices=[{"slice_id":"x","slice_id":"y"}]`, "--slices requires valid JSON (DUPLICATE_KEY)"},
		{`--slices=[{"spec":{"context_refs":["a:9-2"]}}]`, "--slices[0].spec.context_refs: --context-refs: Expected a positive inclusive line range"},
		{`--slices=[{"edits":[]}]`, "--slices[0].edits: Expected an edits array, nonempty for inline or completed edits"},
	} {
		args := []string{"bbx", "submit", root, "--branch=feat/test", "--request-id=r", c.arg}
		raw, err := grammar.Parse(args)
		if err != nil {
			t.Fatal(err)
		}
		if _, err = grammar.DecodeNamespace(raw); err == nil || err.Error() != c.want {
			t.Errorf("%s: got %v want %s", c.arg, err, c.want)
		}
	}
}
