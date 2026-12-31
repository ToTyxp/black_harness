package settings

import (
	"errors"
	"os"
	"testing"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/jsonstrict"
)

func TestThreadSettings(t *testing.T) {
	body, err := os.ReadFile("../../../tests/fixtures/runnersettings.json")
	if err != nil {
		t.Fatal(err)
	}
	data, err := jsonstrict.Decode(body)
	if err != nil {
		t.Fatal(err)
	}
	tc := data.(record)["cases"].([]any)[0].(record)
	p, err := guard.TurnSandboxPolicyFromDict(tc["policy"])
	if err != nil {
		t.Fatal(err)
	}
	params := ThreadParams(record{"multi_agent": true}, p, nil)
	config := params["config"].(record)
	if params["developerInstructions"] != tc["instructions"] || params["approvalPolicy"] != "on-request" ||
		config["features"].(record)["multi_agent"] != true || config["project_doc_max_bytes"] != 0 || config["default_permissions"] != p.ProfileName {
		t.Fatalf("wrong frozen settings %v", params)
	}
	open := record{"approvalPolicy": "on-request", "approvalsReviewer": "user", "activePermissionProfile": record{"id": "test"},
		"sandbox": record{"networkAccess": false, "type": "readOnly"}}
	if err := CheckSecurity(open, p, true); err != nil {
		t.Fatal(err)
	}
	if err := CheckSecurity(record{}, p, false); err != nil {
		t.Fatal(err)
	}
	for _, bad := range []record{
		{"approvalPolicy": "never"}, {"approvalsReviewer": "other"}, {"activePermissionProfile": record{"id": "test", "extends": "unsafe"}},
		{"cwd": "."}, {"sandbox": nil}, {"sandbox": record{"networkAccess": true}},
		{"sandboxPolicy": record{"type": "readOnly", "networkAccess": false, "writableRoots": []any{"writable"}}},
		{"sandboxPolicy": record{"type": "readOnly", "networkAccess": false, "writableRoots": nil}},
	} {
		expectMismatch(t, CheckSecurity(bad, p, false))
	}
	expectMismatch(t, CheckSecurity(record{}, p, true))
}

func expectMismatch(t *testing.T, err error) {
	t.Helper()
	var mismatch SandboxMismatch
	if !errors.As(err, &mismatch) || mismatch.Error() == "" {
		t.Fatalf("did not reject: %v", err)
	}
}

func TestWorkspaceRoots(t *testing.T) {
	dir, tmp, foreign := t.TempDir(), t.TempDir(), t.TempDir()
	p := guard.TurnSandboxPolicy{Role: "worker", Sandbox: "workspace-write", ProfileName: "p", CWD: dir,
		TurnTmp: &tmp, Filesystem: map[string]string{dir: "write", tmp: "write", foreign: "read"}}
	tier := "standard"
	req := record{"effort": "high", "multi_agent": true, "instructions": "task", "model": "fixed"}
	params := ThreadParams(req, p, &tier)
	config := params["config"].(record)
	if params["model"] != "fixed" || params["serviceTier"] != "standard" || params["developerInstructions"] != "task" ||
		config["model_reasoning_effort"] != "high" || config["project_doc_max_bytes"] != nil {
		t.Fatalf("bad worker settings: %v", params)
	}
	for _, flag := range config["features"].(record) {
		if flag != false {
			t.Error("worker feature enabled")
		}
	}
	sandbox := record{"type": "workspaceWrite", "excludeSlashTmp": true, "excludeTmpdirEnvVar": true, "networkAccess": false, "writableRoots": []any{tmp}}
	settings := record{"cwd": dir, "sandboxPolicy": sandbox}
	if err := CheckSecurity(settings, p, false); err != nil {
		t.Fatal(err)
	}
	for _, roots := range []any{nil, []any{"relative"}, []any{dir}, []any{tmp, foreign}} {
		sandbox["writableRoots"] = roots
		expectMismatch(t, CheckSecurity(settings, p, false))
	}
}
