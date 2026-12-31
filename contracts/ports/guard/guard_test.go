package guard_test

import (
	"encoding/json"
	"maps"
	"os"
	"reflect"
	"slices"
	"testing"

	"bbx-go/contracts/ports/guard"
)

type guardCase struct {
	Policy, Status, Lock, Host, RPC, Command map[string]any
	Methods                                  []string
}

func cases(t *testing.T) []guardCase {
	t.Helper()
	b, err := os.ReadFile("../../../tests/fixtures/guardport.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct{ Cases []guardCase }
	if err = json.Unmarshal(b, &fixture); err != nil {
		t.Fatal(err)
	}
	return fixture.Cases
}

func assertWire(t *testing.T, value any, want map[string]any) {
	t.Helper()
	encoded, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	var got map[string]any
	if err = json.Unmarshal(encoded, &got); err != nil || !reflect.DeepEqual(got, want) {
		t.Fatalf("got %s, %v; want %v", encoded, err, want)
	}
}

func TestGuardPortContract(t *testing.T) {
	all := cases(t)
	first := all[0]
	assertWire(t, guard.NewBranchWorktreeStatus("/child", true), first.Status)
	assertWire(t, guard.NewSubagentLock(guard.RoleDeputy), first.Lock)
	assertWire(t, guard.NewHostToolRequest("probe"), first.Host)
	assertWire(t, guard.NewRPCApprovalRequest(guard.RPCCommandApproval), first.RPC)
	assertWire(t, guard.NewExtractedBbxCommand("probe"), first.Command)
	methods := guard.RPCApprovalMethods()
	slices.Sort(methods)
	if !slices.Equal(methods, first.Methods) || guard.IsRPCApprovalMethod("unknown") {
		t.Fatalf("methods %v", methods)
	}
	methods[0] = "unknown"
	for _, method := range first.Methods {
		if !guard.IsRPCApprovalMethod(method) {
			t.Fatalf("lost %s", method)
		}
	}
	for _, tc := range all {
		p, err := guard.TurnSandboxPolicyFromDict(tc.Policy)
		if err != nil {
			t.Fatal(err)
		}
		assertWire(t, p.ToDict(), tc.Policy)
		again, err := guard.TurnSandboxPolicyFromDict(p.ToDict())
		if err != nil || !reflect.DeepEqual(again, p) {
			t.Fatalf("policy round trip %+v, %v", again, err)
		}
	}
	p, err := guard.NewTurnSandboxPolicy(guard.TurnSandboxPolicy{ProfileName: "review:p", PolicyID: "r", Role: "review", Sandbox: "readonly", CWD: "/r", Repo: "/r"})
	if err != nil {
		t.Fatal(err)
	}
	assertWire(t, p, all[2].Policy)
}

func TestPolicyOwnership(t *testing.T) {
	want := cases(t)[1].Policy
	src, err := guard.TurnSandboxPolicyFromDict(want)
	if err != nil {
		t.Fatal(err)
	}
	p, err := guard.NewTurnSandboxPolicy(src)
	if err != nil {
		t.Fatal(err)
	}
	src.EnvSet["K"] = "changed"
	src.Filesystem["/r"] = "none"
	*src.TurnTmp = "changed"
	src.DeniedRoots[0] = "changed"
	src.WritableRoots[0] = "changed"
	out := p.ToDict()
	out["env_set"].(map[string]string)["K"] = "again"
	out["filesystem"].(map[string]string)["/r"] = "read"
	out["writable_roots"].([]string)[0] = "again"
	out["denied_roots"].([]string)[0] = "again"
	assertWire(t, p, want)
}

func TestPolicyErrors(t *testing.T) {
	if _, err := guard.TurnSandboxPolicyFromDict(nil); err == nil || err.Error() != "TurnSandboxPolicy payload must be an object" {
		t.Fatal(err)
	}
	if _, err := guard.NewTurnSandboxPolicy(guard.TurnSandboxPolicy{Sandbox: "bad"}); err == nil || err.Error() != "Invalid sandbox for role" {
		t.Fatal(err)
	}
	base := cases(t)[0].Policy
	for _, tc := range []struct {
		key     string
		invalid any
		want    string
	}{
		{"extra", 1, "Unknown TurnSandboxPolicy fields"},
		{"role", nil, "Invalid TurnSandboxPolicy role: None"},
		{"role", "can't", `Invalid TurnSandboxPolicy role: "can't"`},
		{"role", 2, "Invalid TurnSandboxPolicy role: 2"},
		{"sandbox", "all", "Invalid TurnSandboxPolicy sandbox: 'all'"},
		{"git_dir_access", false, "Invalid TurnSandboxPolicy git_dir_access: False"},
		{"filesystem", nil, "TurnSandboxPolicy filesystem and env_set must be objects"},
		{"env_set", 42, "TurnSandboxPolicy filesystem and env_set must be objects"},
		{"filesystem", map[string]any{"v": true}, "Invalid TurnSandboxPolicy filesystem entry: 'v'=True"},
		{"filesystem", map[string]any{"": "none"}, "Invalid TurnSandboxPolicy filesystem entry: ''='none'"},
		{"env_set", map[string]any{"A": false}, "Invalid TurnSandboxPolicy env_set entry: 'A'"},
		{"env_set", map[string]any{"": "x"}, "Invalid TurnSandboxPolicy env_set entry: ''"},
		{"denied_roots", []any{false}, "TurnSandboxPolicy roots must be lists of non-empty strings"},
		{"writable_roots", "/tmp", "TurnSandboxPolicy roots must be lists of non-empty strings"},
		{"network_access", 1, "TurnSandboxPolicy network_access must be boolean"},
		{"allow_git_write", nil, "TurnSandboxPolicy allow_git_write must be boolean"},
		{"allow_jj", "yes", "TurnSandboxPolicy allow_jj must be boolean"},
		{"profile_name", "", "TurnSandboxPolicy profile_name must be a non-empty string"},
		{"policy_id", nil, "TurnSandboxPolicy policy_id must be a non-empty string"},
		{"cwd", true, "TurnSandboxPolicy cwd must be a non-empty string"},
		{"repo", "", "TurnSandboxPolicy repo must be a non-empty string"},
		{"turn_tmp", "", "TurnSandboxPolicy turn_tmp must be null or a non-empty string"},
	} {
		data := maps.Clone(base)
		data[tc.key] = tc.invalid
		if _, err := guard.TurnSandboxPolicyFromDict(data); err == nil || err.Error() != tc.want {
			t.Errorf("%s=%v, got %v, want %s", tc.key, tc.invalid, err, tc.want)
		}
	}
}

func TestReadonlyWorker(t *testing.T) {
	base := cases(t)[0].Policy
	for k, v := range map[string]any{
		"sandbox": "cow", "network_access": true, "turn_tmp": "/tmp", "writable_roots": []string{"/r"},
		"allow_git_write": true, "allow_jj": true, "git_dir_access": "read", "filesystem": map[string]string{"/r": "write"},
	} {
		data := maps.Clone(base)
		data[k] = v
		if _, err := guard.TurnSandboxPolicyFromDict(data); err == nil || err.Error() != "Invalid readonly worker policy" {
			t.Errorf("worker %s: %v", k, err)
		}
	}
}
