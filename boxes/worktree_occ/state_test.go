package worktree_occ

import (
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"testing"

	"bbx-go/vocab"
)

func stateRequireCode(t *testing.T, err error, code string) {
	t.Helper()
	var domain *vocab.BbxError
	if !errors.As(err, &domain) || domain.Code != code {
		t.Fatalf("want %s, got %v", code, err)
	}
}

func stateMust(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func TestOCCStateContract(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occstate.json")
	stateMust(t, err)
	s := NewState(t.TempDir(), "workspace")
	for _, raw := range fixture["cases"].([]any) {
		row := raw.(map[string]any)
		request, ok := row["request"].(map[string]any)
		id, _ := row["request_id"].(string)
		if ok {
			id = request["request_id"].(string)
			stateMust(t, s.IndexRequest(request))
			stateMust(t, s.IndexRequest(request))
		}
		path, err := s.RequestPath(id, false)
		stateMust(t, err)
		if path != filepath.Join(s.Common, row["path"].(string)) {
			t.Fatalf("request %s stored at %s", id, path)
		}
		got, err := ReadJSON(path)
		stateMust(t, err)
		want, _ := row["stored"].(map[string]any)
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("request %s: got %#v, want %#v", id, got, want)
		}
	}
	stateRequireCode(t, s.IndexRequest(map[string]any{"request_id": "r", "run_id": "other"}), "REQUEST_CONFLICT")
	stateRequireCode(t, s.IndexRequest(map[string]any{}), "BAD_STATE_RECORD")
	path, err := s.RequestPath("r", false)
	stateMust(t, err)
	stateMust(t, os.WriteFile(path, []byte("{"), 0600))
	stateRequireCode(t, s.IndexRequest(map[string]any{"request_id": "r"}), "BAD_STATE_RECORD")
}

func TestStateDirectories(t *testing.T) {
	root := t.TempDir()
	s := NewState(root, "workspace")
	dir, err := s.Archive("runs", true)
	stateMust(t, err)
	if dir != filepath.Join(root, "bbx", "archive", "runs") {
		t.Fatalf("archive path %s", dir)
	}
	got, err := s.Archive("runs", true)
	stateMust(t, err)
	if got != dir {
		t.Fatal(got)
	}
	if _, err := Directory(filepath.Join(root, "missing", "child"), true); !os.IsNotExist(err) {
		t.Fatalf("unexpected mkdir result: %v", err)
	}
	s = NewState(t.TempDir(), "workspace")
	stateMust(t, os.Symlink(root, s.Root))
	_, err = s.Archive("runs", false)
	stateRequireCode(t, err, "BAD_STATE_PATH")
	stateRequireCode(t, s.IndexRequest(map[string]any{"request_id": "r"}), "BAD_STATE_PATH")
}

func TestIndexRequestTypedSlices(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	req := map[string]any{"request_id": "r", "slices": []string{"one", "two"}}
	stateMust(t, s.IndexRequest(req))
	stateMust(t, s.IndexRequest(req))
	req["slices"] = []string{"two", "one"}
	stateRequireCode(t, s.IndexRequest(req), "REQUEST_CONFLICT")
}

func TestStateRecordErrors(t *testing.T) {
	root := t.TempDir()
	path := filepath.Join(root, "data")
	for _, value := range []string{"[]", `{"id":1,"id":2}`} {
		stateMust(t, os.WriteFile(path, []byte(value), 0600))
		_, err := ReadJSON(path)
		stateRequireCode(t, err, "BAD_STATE_RECORD")
	}
	f, err := os.Open(path)
	stateMust(t, err)
	stateMust(t, f.Close())
	_, err = readOpenedRecord(f)
	stateRequireCode(t, err, "BAD_STATE_RECORD")
	link := filepath.Join(root, "linked")
	stateMust(t, os.Symlink(path, link))
	for _, unreadable := range []string{link, root} {
		_, err = ReadJSON(unreadable)
		stateRequireCode(t, err, "BAD_STATE_RECORD")
	}
	stateMust(t, WriteJSON(path, map[string]any{"key": "value"}))
	info, err := os.Stat(path)
	stateMust(t, err)
	snapshot, err := ReadJSONWithMtime(path)
	stateMust(t, err)
	if snapshot.MtimeNS != info.ModTime().UnixNano() || snapshot.Data["key"] != "value" {
		t.Fatalf("wrong snapshot %+v", snapshot)
	}
}

func TestStateScan(t *testing.T) {
	root := t.TempDir()
	sub := filepath.Join(root, "nested")
	missing, err := Scan(sub, "*", true)
	if err != nil || len(missing) != 0 {
		t.Fatalf("missing path %v %v", missing, err)
	}
	stateMust(t, os.Mkdir(sub, 0700))
	top := filepath.Join(root, "root.json")
	nested := filepath.Join(sub, "nested.json")
	stateMust(t, WriteJSON(top, map[string]any{}))
	stateMust(t, WriteJSON(nested, map[string]any{}))
	stateMust(t, os.Symlink(root, filepath.Join(sub, "loop")))
	got, err := Scan(root, "*.json", true)
	stateMust(t, err)
	if !slices.Equal(got, []string{top, nested}) {
		t.Fatalf("scan %v", got)
	}
	if _, err = Scan(root, "[", false); !errors.Is(err, filepath.ErrBadPattern) {
		t.Fatal(err)
	}
	_, err = Scan(top, "*", false)
	stateRequireCode(t, err, "BAD_STATE_RECORD")
	stateMust(t, os.Chmod(sub, 0))
	t.Cleanup(func() { stateMust(t, os.Chmod(sub, 0700)) })
	_, err = Scan(root, "*", true)
	stateRequireCode(t, err, "BAD_STATE_RECORD")
}
