package cli

import (
	"errors"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"

	"bbx-go/assembly/container"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/worktree"
)

type sliceMutation struct {
	worktree.WorktreeOccPort
	guard.SecurityGuardPort
	patch, original, result                sliceRecord
	calls                                  []string
	repo, runID, sliceID, reason, verifier string
	pathFailure, verifyFailure             *string
	writeErr                               error
}

func (p *sliceMutation) ValidateBBXPaths(command string, values sliceRecord, cwd string, child *string, review bool) (*string, error) {
	p.calls = append(p.calls, command+":paths")
	p.repo = values["repo"].(string)
	p.original = maps.Clone(values["patch"].(sliceRecord))
	return p.pathFailure, nil
}
func (p *sliceMutation) ValidateVerifyCommand(command, cwd string) (*string, error) {
	p.calls = append(p.calls, "verify")
	p.verifier = command
	if cwd != p.repo {
		return nil, errors.New("wrong verifier checkout")
	}
	return p.verifyFailure, nil
}
func (p *sliceMutation) UpdateSpec(repo, id, sid string, patch sliceRecord) (sliceRecord, error) {
	p.calls = append(p.calls, "update")
	if repo != p.repo {
		return nil, errors.New("wrong update checkout")
	}
	p.runID, p.sliceID, p.patch = id, sid, patch
	return p.result, p.writeErr
}
func (p *sliceMutation) RecastSlice(repo, id, sid, reason string) (sliceRecord, error) {
	p.calls = append(p.calls, "recast")
	p.repo, p.runID, p.sliceID, p.reason = repo, id, sid, reason
	return p.result, p.writeErr
}
func (p *sliceMutation) runtime() *container.RuntimeContainer {
	return &container.RuntimeContainer{OCC: p, Guard: p}
}

func TestSliceUpdateContract(t *testing.T) {
	for _, sample := range sliceFixture(t, "sliceupdate")["cases"].([]any) {
		c := sample.(sliceRecord)
		port := &sliceMutation{result: c["result"].(sliceRecord)}
		request := c["request"].(sliceRecord)
		var result sliceRecord
		var code int
		var err error
		switch c["command"] {
		case "update-spec":
			args := sliceArgs(t, "update-spec", "--patch", "-")
			result, code, err = HandleUpdateSpec(port.runtime(), args, strings.NewReader(`{"intent":"refresh","verify_cmd":"go test ./..."}`))
			if !reflect.DeepEqual(port.patch, request["patch"]) || !slices.Equal(port.calls, []string{"update-spec:paths", "verify", "update"}) || port.verifier != "go test ./..." {
				t.Errorf("update %+v", port)
			}
		case "recast":
			args := sliceArgs(t, "recast", "--reason", "reset")
			result, code, err = HandleRecast(port.runtime(), args)
			if port.reason != request["reason"] || !slices.Equal(port.calls, []string{"recast"}) {
				t.Errorf("recast %+v", port)
			}
		default:
			t.Fatal("unknown fixture")
		}
		if err != nil || !reflect.DeepEqual(result, c["receipt"]) || code != c["exit"] || port.runID != "batch" || port.sliceID != "one" {
			t.Fatalf("%v %d %v, want %v", result, code, err, c)
		}
	}
}

func TestSliceUpdateHandoff(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Chdir(home)
	brain := container.AGYBrainDir()
	if !strings.HasPrefix(brain, home+string(filepath.Separator)) {
		t.Fatalf("unisolated session directory %s", brain)
	}
	id := "00000000-0000-4000-8000-000000000001"
	if err := os.MkdirAll(filepath.Join(brain, id), 0700); err != nil {
		t.Fatal(err)
	}
	for _, file := range []string{"plan.md", "review.md"} {
		if err := os.WriteFile(file, []byte("private source text"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	args := sliceArgs(t, "update-spec", "--patch", `{"plan":"plan.md","prior_review":"review.md","agy_session_dir":"`+id+`"}`)
	port := &sliceMutation{result: sliceRecord{"spec_version": 3}}
	result, code, err := HandleUpdateSpec(port.runtime(), args, nil)
	if err != nil || code != 0 || result["spec_version"] != 3 {
		t.Fatalf("update: %v %v", result, err)
	}
	if port.original["plan"] != "plan.md" || port.patch["plan"] != filepath.Join(home, "plan.md") || port.patch["prior_review"] != filepath.Join(home, "review.md") || port.patch["agy_session_dir"] != filepath.Join(brain, id) {
		t.Fatalf("operand resolution %+v", port)
	}
	if args.Values["patch"].(sliceRecord)["plan"] != "plan.md" {
		t.Fatal("rewrote caller input")
	}
}

func TestSliceUpdateRejections(t *testing.T) {
	args := sliceArgs(t, "update-spec", "--patch", "-")
	denial := "denied"
	for _, c := range []struct {
		text, phase, code string
		host, verify      *string
	}{
		{"[", "update-spec", "INVALID_JSON", nil, nil},
		{"[]", "cli", "INVALID_ARGUMENTS", nil, nil},
		{`{"plan":"missing"}`, "update-spec", "HOST_PATH_DISALLOWED", &denial, nil},
		{`{"plan":"missing","verify_cmd":"cmd"}`, "update-spec", "VERIFY_CMD_DISALLOWED", nil, &denial},
		{`{"prior_review":"missing"}`, "update-spec", "SOURCE_FILE_NOT_FOUND", nil, nil},
		{`{"agy_session_dir":"missing-session"}`, "cli", "AGY_SESSION_NOT_FOUND", nil, nil},
	} {
		port := &sliceMutation{pathFailure: c.host, verifyFailure: c.verify}
		_, _, err := HandleUpdateSpec(port.runtime(), args, strings.NewReader(c.text))
		assertSliceError(t, err, c.phase, c.code)
		if port.patch != nil {
			t.Fatal("wrote rejected patch")
		}
	}
	fault := errors.New("save failed")
	port := &sliceMutation{writeErr: fault}
	if _, _, err := HandleRecast(port.runtime(), sliceArgs(t, "recast")); !errors.Is(err, fault) || port.reason != "" {
		t.Fatal(err)
	}
	if _, _, err := HandleUpdateSpec(port.runtime(), args, strings.NewReader(`{"intent":"new"}`)); !errors.Is(err, fault) {
		t.Fatal(err)
	}
}
