package worktree_occ

import (
	"maps"
	"os"
	"reflect"
	"strings"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func replayFixture(t *testing.T) map[string]any {
	t.Helper()
	f, err := ReadJSON("../../tests/fixtures/occreplay.json")
	leaseOK(t, err)
	return f
}

func TestOCCReplay(t *testing.T) {
	f := replayFixture(t)
	run := leaseObject(f["run"])
	cases := leaseList(f["cases"])
	if len(cases) != 7 {
		t.Fatal("missing replay samples")
	}
	for _, raw := range cases {
		c := leaseObject(raw)
		s := NewState(t.TempDir(), "workspace")
		switch c["mode"] {
		case "hot", "hot_conflict", "other_target":
			leaseOK(t, s.SaveRun(run))
		case "archive":
			dir, err := s.Archive(vocab.RunLocksSubdir, true)
			leaseOK(t, err)
			leaseOK(t, WriteJSON(dir+"/run.json", run))
		case "index_only", "index_conflict":
			leaseOK(t, s.IndexRequest(leaseObject(run["request"])))
		}
		got, err := replayRequest(s.Locks(), leaseText(c["target"]), "R", leaseText(c["fingerprint"]))
		switch {
		case c["error"] != nil:
			if e := leaseCode(t, err, leaseText(c["error"])); e.Message != c["message"] || got != nil {
				t.Fatal(e, got)
			}
		case c["result"] == nil:
			if got != nil || err != nil {
				t.Fatalf("got %#v, err %#v", got, err)
			}
		default:
			leaseOK(t, err)
			actual, err := RecordMap(got)
			leaseOK(t, err)
			if !reflect.DeepEqual(actual, c["result"]) {
				t.Fatal(c["mode"], actual, c["result"])
			}
		}
	}
}

func TestOCCReplayIndexErrors(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	run := leaseObject(replayFixture(t)["run"])
	index := leaseObject(run["request"])
	target := leaseText(run["target_ref"])
	check := func() {
		t.Helper()
		if _, _, err := indexedRun(s, index, target, "R", "expected"); err == nil {
			t.Fatal("bad index accepted")
		}
	}
	receipt := leaseObject(index["receipt"])
	ticket := leaseObject(leaseList(receipt["tickets"])[0])
	binding := leaseObject(ticket["binding"])
	receipt["run_id"], ticket["run_id"], binding["run_id"] = "../wrong", "../wrong", "../wrong"
	check()
	receipt["run_id"], ticket["run_id"], binding["run_id"] = "run", "run", "run"
	_, _, err := indexedRun(s, index, "other", "R", "expected")
	leaseCode(t, err, "INVALID_JOB_RECEIPT")
	leaseOK(t, os.Mkdir(s.Root, 0700))
	dir := s.Root + "/" + vocab.RunLocksSubdir
	leaseOK(t, os.Symlink(s.Common, dir))
	check()
	leaseOK(t, os.Remove(dir))
	leaseOK(t, os.Mkdir(dir, 0700))
	leaseOK(t, os.WriteFile(dir+"/run.json", []byte("{"), 0600))
	check()
	leaseOK(t, WriteJSON(dir+"/run.json", map[string]any{"run_id": "other"}))
	check()
	leaseOK(t, s.SaveRun(run))
	leaseOK(t, s.IndexRequest(index))
	result, err := replayRequest(s.Locks(), target, "R", "expected")
	if err != nil || result == nil || !result.Replayed {
		t.Fatalf("indexed replay %v %v", result, err)
	}
}

func TestOCCReplayStorage(t *testing.T) {
	run := leaseObject(replayFixture(t)["run"])
	target := leaseText(run["target_ref"])
	check := func(s *State) {
		t.Helper()
		if _, err := replayRequest(s.Locks(), target, "R", "expected"); err == nil {
			t.Fatal("accepted invalid record")
		}
	}
	for _, dir := range []string{vocab.RequestsSubdir, vocab.RunLocksSubdir, vocab.ArchiveSubdir} {
		s := NewState(t.TempDir(), "workspace")
		leaseOK(t, os.Mkdir(s.Root, 0700))
		leaseOK(t, os.Symlink(s.Common, s.Root+"/"+dir))
		check(s)
	}
	s := NewState(t.TempDir(), "workspace")
	req, err := s.RequestPath("R", true)
	leaseOK(t, err)
	leaseOK(t, os.WriteFile(req, []byte("{"), 0600))
	check(s)
	leaseOK(t, os.Remove(req))
	run["instance_id"] = "other"
	leaseOK(t, s.SaveRun(run))
	check(s)
	target = "refs/heads/feat/task"
	run["target_ref"] = target
	identity := "inst_live"
	run["instance_id"] = identity
	ticket := leaseObject(leaseList(leaseObject(leaseObject(run["request"])["receipt"])["tickets"])[0])
	ticket["branch"] = vocab.ShortBranchName(target)
	ticket["instance_id"] = identity
	leaseObject(ticket["binding"])["instance_id"] = identity
	leaseOK(t, s.SaveRun(run))
	path, err := InstancePath(s, target, true)
	leaseOK(t, err)
	leaseOK(t, os.WriteFile(path, []byte("{"), 0600))
	check(s)
	leaseOK(t, os.Remove(path))
	b := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(target), identity)
	leaseOK(t, SaveBranchSnapshot(s, b, SaveSnapshotOptions{}))
	got, err := replayRequest(s.Locks(), target, "R", "expected")
	if err != nil || got == nil || !got.Replayed {
		t.Fatalf("got %#v, err %#v", got, err)
	}
	run["delegation_generation"] = 1
	leaseOK(t, s.SaveRun(run))
	_, err = replayRequest(s.Locks(), target, "R", "expected")
	leaseCode(t, err, "DELEGATION_NOT_FOUND")
}

func TestOCCPublishWarnings(t *testing.T) {
	s := NewState(t.TempDir(), "workspace")
	run := leaseObject(replayFixture(t)["run"])
	receipt, err := replayReceipt(run, "R")
	leaseOK(t, err)
	receipt.Replayed = false
	if _, err := publishSubmit(NewState(s.Common+"/absent", "").Locks(), run, receipt, false); err == nil {
		t.Fatal("publish failed silently")
	}
	dir, err := s.Subdir(vocab.RunLocksSubdir, true)
	leaseOK(t, err)
	leaseOK(t, os.WriteFile(dir+"/other.json", []byte("{"), 0600))
	leaseOK(t, os.Symlink(s.Common, s.Root+"/"+vocab.LeasesSubdir))
	requests, err := s.Subdir(vocab.RequestsSubdir, true)
	leaseOK(t, err)
	leaseOK(t, os.Chmod(requests, 0555))
	got, err := publishSubmit(s.Locks(), run, receipt, false)
	leaseOK(t, os.Chmod(requests, 0700))
	leaseOK(t, err)
	if got.LeaseIndexWarning == nil || !strings.Contains(*got.LeaseIndexWarning, "BAD_STATE_PATH RECEIPT_RETIRE_FAILED:BAD_STATE_RECORD REQUEST_INDEX_WRITE_FAILED:PermissionError") {
		t.Fatalf("missing warnings %+v", got)
	}
	receipt.Replayed = true
	got, err = publishSubmit(s.Locks(), run, receipt, true)
	if err != nil || got.LeaseIndexWarning == nil || *got.LeaseIndexWarning != "BAD_STATE_PATH" {
		t.Fatal(got, err)
	}
	other := maps.Clone(leaseObject(run["request"]))
	other["sha256"] = "different"
	leaseOK(t, s.IndexRequest(other))
	_, err = publishSubmit(s.Locks(), run, worktree.SubmitResult{Replayed: true}, false)
	leaseCode(t, err, "REQUEST_CONFLICT")
}
