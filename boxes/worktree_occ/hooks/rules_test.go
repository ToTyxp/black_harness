package hooks

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"slices"
	"strings"
	"testing"
)

func TestOCCHooksContract(t *testing.T) {
	var f struct {
		Baseline string
		Cases    []struct {
			Message, Raw, Text string
			Identity           [3]string
			Lines              []string
			Limit              int
			Change             [][3]string
		}
	}
	raw, err := os.ReadFile("../../../tests/fixtures/occ_hooks.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatal(err)
	}
	if f.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(f.Cases) == 0 {
		t.Fatal("missing hook oracle")
	}
	for _, c := range f.Cases {
		if MaxBlobBytes() != c.Limit || BlobLimit() != c.Text {
			t.Fatal("guard policy mismatch")
		}
		got, err := BodyLines(c.Message, c.Identity, true, false)
		if err != nil || !slices.Equal(got, c.Lines) {
			t.Fatalf("body %v %v", got, err)
		}
		checked, err := BodyLines(strings.Join(got, "\r\n"), c.Identity, false, false)
		if err != nil || !slices.Equal(checked, got) {
			t.Fatalf("invalid stamped body %v %v", checked, err)
		}
		ch, err := RawChanges([]byte(c.Raw))
		if err != nil || len(ch) != len(c.Change) {
			t.Fatalf("raw %v %v", ch, err)
		}
		for i, change := range ch {
			if [3]string{change.Path, change.Mode, change.OID} != c.Change[i] {
				t.Fatalf("wrong change %+v", change)
			}
		}
	}
}

func TestCardRejections(t *testing.T) {
	ids := [3]string{"r", "ui", "round"}
	card := "feat(ui): valid\nIntent: text\nApproach: text\nVerify: text\n"
	msg := card + F3Format
	for _, tc := range []struct {
		input  string
		stamp  bool
		reason string
	}{
		{"", true, "title"}, {"wrong", true, "title"}, {"fix(ui):  double", true, "title"},
		{card, true, "must end"}, {msg, false, "Missing BBX"},
		{msg + "\nBBX-Run: r", true, "must match"},
		{"feat(ui): valid\n" + F3Format, true, "in order"},
		{strings.Replace(msg, "Verify:", "Bad:", 1), true, "in order"},
		{strings.Replace(msg, "Verify: text", "Verify: ", 1), true, "requires a value"},
	} {
		if _, err := BodyLines(tc.input, ids, tc.stamp, false); err == nil || !strings.Contains(err.Error(), tc.reason) {
			t.Errorf("want %s got %v", tc.reason, err)
		}
	}
	if _, err := BodyLines(card, ids, true, true); err != nil {
		t.Fatal(err)
	}
	for _, bad := range []string{"..", "abc.lock", "a..b", "a/b"} {
		ids[0] = bad
		if _, err := BodyLines(msg, ids, true, false); err == nil {
			t.Errorf("bad identity %q", bad)
		}
	}
}

func TestBlobSizes(t *testing.T) {
	if limitText(31) != "31 bytes" {
		t.Fatal("non-MiB policy")
	}
	if ch, err := RawChanges(nil); err != nil || len(ch) != 0 {
		t.Fatal("empty change parser")
	}
	if _, err := RawChanges([]byte("bad")); err == nil {
		t.Fatal("malformed metadata")
	}
	blobs := map[string]string{"b": "file2", "a": "file"}
	for _, row := range []string{"", "a blob 1", "a commit 1", "a blob bad", "x blob 1", "   "} {
		if _, err := ReadBlobSizes(blobs, func(input []byte, args ...string) ([]byte, error) {
			if string(input) != "a\nb\n" {
				t.Fatalf("blob request %q", input)
			}
			return []byte(row), nil
		}); err == nil {
			t.Errorf("accepted %q", row)
		}
	}
	scope := map[string]any{"allowed": []string{"d/**"}, "protected": []string{}}
	if err := CheckChanges([]Change{{"d/y", "000000", ""}}, scope, nil, ""); err != nil {
		t.Fatal(err)
	}
	for _, c := range []Change{{"private", "000000", ""}, {"d/y", "160000", "oid"}, {"d/y", "100644", "oid"}} {
		err := CheckChanges([]Change{c}, scope, func([]byte, ...string) ([]byte, error) {
			return []byte(fmt.Sprintf("oid blob %d", MaxBlobBytes()+1)), nil
		}, "")
		if err == nil {
			t.Fatalf("accepted %+v", c)
		}
	}
	fail := errors.New("cat-file failed")
	if err := CheckChanges([]Change{{"d/y", "100644", "oid"}}, scope, func([]byte, ...string) ([]byte, error) { return nil, fail }, ""); !errors.Is(err, fail) {
		t.Fatal(err)
	}
}

func TestHookLinks(t *testing.T) {
	scope := map[string]any{"allowed": []string{"**"}, "protected": []string{"private", "d/secret"}}
	links := []Change{{"d/link", "120000", "link"}}
	index := "120000 link 0\td/link\x00100644 f 0\td/file\x00160000 sub 0\td/sub\x00120000 more 0\td/chain\x00"
	tree := "120000 blob link\td/link\x00100644 blob f\td/file\x00"
	for _, tc := range []struct{ target, entries, tree, reason string }{
		{"file", index, "", ""}, {"./file", index, "", ""}, {"missing", index, "", ""}, {"file", tree, "tree", ""},
		{"chain", index, "", ""}, {"../d/file", index, "", ""}, {"unresolved", tree, "tree", "Unresolved"},
		{"../private", index, "", "Protected path"}, {"secret/../file", index, "", "Protected path"},
		{"foo/child", index, "", "Unresolved"}, {"link", index, "", "cycle"}, {"file/sub", index, "", "Invalid symlink"}, {"sub", index, "", "Invalid symlink"},
		{"../../file", index, "", "escapes"}, {"~other", index, "", "escapes"}, {"bad\\name/../file", index, "", "Invalid repository"},
		{"file", "bad", "", "Malformed"}, {"file", "100644 oid 2\tpath", "", "Unmerged"},
		{"file", index + "100644 oid 0\tD/FILE", "", "Ambiguous"}, {"file", index + "100644 z 0\td/file/sub", "", "Ambiguous"},
		{"file", "fail", "", "ls-files failed"}, {"fail", index, "", "blob failed"},
	} {
		git := func(input []byte, args ...string) ([]byte, error) {
			switch args[0] {
			case "ls-files", "ls-tree":
				if (tc.tree == "") != (args[0] == "ls-files") {
					t.Fatal("mixed index/tree source")
				}
				if tc.entries == "fail" {
					return nil, errors.New("ls-files failed")
				}
				return []byte(tc.entries), nil
			case "cat-file":
				if input != nil {
					return []byte("link blob 3\n"), nil
				}
				if tc.target == "fail" {
					return nil, errors.New("blob failed")
				}
				if args[2] == "more" {
					return []byte("file"), nil
				}
				return []byte(tc.target), nil
			}
			t.Fatal(args)
			return nil, nil
		}
		err := CheckChanges(links, scope, git, tc.tree)
		if (err == nil) != (tc.reason == "") || err != nil && !strings.Contains(err.Error(), tc.reason) {
			t.Errorf("target %q: got %v want %s", tc.target, err, tc.reason)
		}
	}
}

func TestCardUnitSeparator(t *testing.T) {
	ids := [3]string{"r", "ui", "r1"}
	message := "feat(ui): valid\nIntent: x\nApproach: work\nVerify: check\n" + F3Format
	if _, err := BodyLines(strings.Replace(message, "Intent: x", "Intent: \x1f", 1), ids, true, false); err == nil || err.Error() != "Each commit body field requires a value" {
		t.Fatalf("unit separator value: %v", err)
	}
	lines, err := BodyLines(message+"\n\x1f", ids, true, false)
	if err != nil || len(lines) != 9 || lines[5] != "" {
		t.Fatalf("trailing whitespace %q: %v", lines, err)
	}
	if _, err := BodyLines(message+"\n\x1fBBX-Run\x1f: r", ids, true, false); err == nil || !strings.Contains(err.Error(), "must match") {
		t.Fatalf("misplaced trailer: %v", err)
	}
}
