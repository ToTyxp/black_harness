package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func activatedSample(t *testing.T, w workspace, extend bool) {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(w.root, suiteManifest))
	if err != nil {
		t.Fatal(err)
	}
	var entries map[string]any
	if err := json.Unmarshal(data, &entries); err != nil {
		t.Fatal(err)
	}
	entries["activation_version"] = 1
	for _, k := range []string{"checks", "suites"} {
		for _, row := range entries[k].([]any) {
			s := row.(map[string]any)
			if extend && s["id"] == "check_fast" {
				current, _ := s["required"].([]any)
				s["required"] = append(current, "cmd/bbx-check:TestCatalogHistoryInputs")
			}
			if s["id"] != "observer-node" && s["release"] == nil {
				s["state"] = "已启用"
			}
		}
	}
	data, err = json.Marshal(entries)
	if err != nil {
		t.Fatal(err)
	}
	write(t, w.root, suiteManifest, string(data))
}

func TestMergePreservesAllCatalogParents(t *testing.T) {
	w := repository(t)
	activatedSample(t, w, false)
	first := snapshot(t, w, "test(catalog):启用登记")
	gitTest(t, w, "switch", "-qc", "more")
	activatedSample(t, w, true)
	other := snapshot(t, w, "test(catalog):增加验收项")
	if err := w.replay(other); err != nil {
		t.Fatal(err)
	}
	gitTest(t, w, "switch", "-q", "main")
	gitTest(t, w, "merge", "--no-ff", "--no-commit", "-s", "ours", "more")
	check := func(err error) {
		t.Helper()
		if err == nil || !strings.Contains(err.Error(), other) || !strings.Contains(err.Error(), "check_fast") {
			t.Fatal(err)
		}
	}
	check(w.commit(""))
	gitTest(t, w, "commit", "-qm", "test(catalog):丢失第二父验收项")
	check(w.replay("HEAD"))
	if err := w.replay(first); err != nil {
		t.Fatal(err)
	}
}

func TestCatalogHistoryInputs(t *testing.T) {
	w := repository(t)
	gitTest(t, w, "rm", "-q", "--cached", suiteManifest)
	gitTest(t, w, "commit", "-qm", "test(sample):旧树")
	prior := gitTest(t, w, "rev-parse", "HEAD")
	if err := w.transitions(w.root, "", prior); err != nil {
		t.Fatal(err)
	}
	if err := w.transitions(w.root, "missing", ""); err == nil {
		t.Fatal("bad revision")
	}
	if err := w.transitions(t.TempDir(), "", prior); err == nil {
		t.Fatal("missing candidate")
	}
	if err := w.transitions(w.root, "", strings.Repeat("a", 40)); err == nil {
		t.Fatal("missing parent")
	}
	write(t, w.root, suiteManifest, "")
	empty := snapshot(t, w, "test(sample):空文件")
	if err := w.transitions(w.root, "", empty); err == nil || !strings.Contains(err.Error(), "为空") {
		t.Fatal(err)
	}
	write(t, w.root, ".git/MERGE_HEAD", "HEAD\n")
	if _, err := w.catalogParents("", prior); err == nil {
		t.Fatal("expected full parent ID")
	}
	file := filepath.Join(w.root, ".git", "MERGE_HEAD")
	if err := os.Remove(file); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(file, 0700); err != nil {
		t.Fatal(err)
	}
	if _, err := w.catalogParents("", prior); err == nil {
		t.Fatal("invalid parent metadata")
	}
}
