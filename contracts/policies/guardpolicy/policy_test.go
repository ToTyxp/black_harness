package guardpolicy

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
)

func TestGuardPolicyContract(t *testing.T) {
	p := GetGuardPolicy()
	if p.Limits != (GuardLimits{2097152, 3}) || p.Paths.RunsRoot != "~/.gemini-codex-runs" ||
		!reflect.DeepEqual(p.Paths.NonCoordinatorDeniedSubpaths, [][]string{{".system_generated", "logs"}}) {
		t.Fatalf("paths and limits: %+v %+v", p.Paths, p.Limits)
	}
	if !slices.Equal(p.HostConfirmation.ForceAskBBXFlags["gc"], []string{"--apply"}) ||
		!slices.Equal(p.HostConfirmation.AskBBX, []string{"update-spec"}) ||
		!slices.Equal(p.HostConfirmation.ForceAskBBX, []string{"merge-main"}) ||
		!slices.Equal(p.HostRoles.CodexSubagentBBX, []string{"help", "status"}) ||
		!slices.Equal(p.HostRoles.HostSubagentBBX, []string{"help", "status", "consult"}) {
		t.Fatalf("confirmation and roles: %+v %+v", p.HostConfirmation, p.HostRoles)
	}
	worker := p.RPCRoles["worker"]["readonly"]
	if worker.PolicyID() != "guard:rpc_roles.worker.readonly" || worker.GitDirAccess != "none" || worker.JJDirAccess != "none" ||
		worker.AllowGitWrite || worker.AllowJJ || !p.RPCRoles["exec"]["cow"].AllowGitWrite {
		t.Fatalf("sandbox roles: %+v", p.RPCRoles)
	}
	template := p.Sandboxes["readonly"]
	if template.NetworkAccess || template.CWDAccess != "read" || template.RootAccess != "read" || template.PrivateTmp || template.EnvSet["GIT_OPTIONAL_LOCKS"] != "0" {
		t.Fatalf("readonly template: %+v", template)
	}
	template.EnvSet["GIT_OPTIONAL_LOCKS"] = "1"
	delete(p.RPCRoles["worker"], "readonly")
	if fresh := Default(); fresh.Sandboxes["readonly"].EnvSet["GIT_OPTIONAL_LOCKS"] != "0" || len(fresh.RPCRoles["worker"]) != 1 {
		t.Fatal("caller mutated shared policy")
	}
}

func edited(t *testing.T, key string, value any) []byte {
	t.Helper()
	var root map[string]any
	if err := json.Unmarshal([]byte(DefaultJSON), &root); err != nil {
		t.Fatal(err)
	}
	obj := root
	keys := strings.Split(key, ".")
	for _, part := range keys[:len(keys)-1] {
		obj = obj[part].(map[string]any)
	}
	obj[keys[len(keys)-1]] = value
	data, err := json.Marshal(root)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func rejected(t *testing.T, key string, value any, reason string) {
	t.Helper()
	if _, err := Parse(edited(t, key, value)); err == nil || !strings.Contains(err.Error(), reason) {
		t.Fatalf("%s=%v: got %v, want %s", key, value, err, reason)
	}
}

func TestLoadGuardPolicy(t *testing.T) {
	path := filepath.Join(t.TempDir(), "guard-policy.json")
	if _, err := LoadGuardPolicy(path); err == nil || !strings.Contains(err.Error(), path) {
		t.Fatal(err)
	}
	const field = "paths.non_coordinator_denied_subpaths"
	if err := os.WriteFile(path, edited(t, field, [][]string{{"Logs"}, {"a", "a"}}), 0600); err != nil {
		t.Fatal(err)
	}
	p, err := LoadGuardPolicy(path)
	if err != nil || !reflect.DeepEqual(p.Paths.NonCoordinatorDeniedSubpaths, [][]string{{"logs"}, {"a", "a"}}) {
		t.Fatalf("folded paths: %v %v", p.Paths.NonCoordinatorDeniedSubpaths, err)
	}
	if _, err := Parse([]byte(`{"schema_version":1,"schema_version":1}`)); err == nil || !strings.Contains(err.Error(), "Duplicate") {
		t.Fatal(err)
	}
	defer func() {
		if recover() == nil {
			t.Fatal("invalid embedded data accepted")
		}
	}()
	mustParse("{")
}

func TestDeniedSubpaths(t *testing.T) {
	for _, bad := range []any{nil, []any{}, "logs", []string{"logs"}, [][]string{{}}, [][]int{{1}}} {
		rejected(t, "paths.non_coordinator_denied_subpaths", bad, "non_coordinator_denied_subpaths")
	}
	for _, bad := range []string{"", ".", "..", "a/b", "a\\b", "a\x00b"} {
		rejected(t, "paths.non_coordinator_denied_subpaths", [][]string{{"logs"}, {bad}}, "non_coordinator_denied_subpaths")
	}
}

func TestInvalidPolicySections(t *testing.T) {
	for _, tc := range []struct {
		key    string
		v      any
		reason string
	}{
		{"extra", true, "root"}, {"schema_version", true, "schema_version"}, {"limits", nil, "limits"},
		{"paths", nil, "paths"}, {"paths.credential_roots", nil, "credential_roots"}, {"paths.runs_root", " ", "runs_root"},
		{"host_confirmation", nil, "host_confirmation"},
		{"host_confirmation.force_ask_bbx_flags", map[string]any{}, "force_ask_bbx_flags"},
		{"host_confirmation.force_ask_bbx_flags", map[string]any{"": []string{"--flag"}}, "force_ask_bbx_flags"},
		{"host_confirmation.force_ask_bbx_flags.gc", nil, "force_ask_bbx_flags.gc"},
		{"host_confirmation.release_scripts", nil, "release_scripts"},
		{"host_roles", nil, "host_roles"}, {"host_roles.squad_lead_bbx", nil, "squad_lead_bbx"},
		{"sandboxes", nil, "sandboxes"}, {"sandboxes.readonly", nil, "readonly"},
		{"sandboxes.cow.env_set", nil, "env_set"}, {"sandboxes.cow.env_set", map[string]string{"": "x"}, "env_set"},
		{"sandboxes.cow.env_set.X", 1, "env_set.X"}, {"sandboxes.cow.root_access", nil, "root_access"},
		{"sandboxes.cow.cwd_access", "bad", "cwd_access"}, {"sandboxes.cow.network_access", 0, "network_access"},
		{"sandboxes.cow.private_tmp", 1, "private_tmp"},
		{"rpc_roles", nil, "rpc_roles"}, {"rpc_roles.exec", nil, "rpc_roles.exec"},
		{"rpc_roles.exec.sandboxes", nil, "non-empty object"},
		{"rpc_roles.worker.sandboxes.cow", nil, "exactly the readonly"},
		{"rpc_roles.exec.sandboxes.bad", nil, "unknown sandbox"},
		{"rpc_roles.review.sandboxes.cow", nil, "review.sandboxes.cow"},
		{"rpc_roles.review.sandboxes.cow.git_dir_access", nil, "git_dir_access"},
		{"rpc_roles.review.sandboxes.cow.jj_dir_access", false, "jj_dir_access"},
		{"rpc_roles.review.sandboxes.cow.allow_git_write", nil, "allow_git_write"},
		{"rpc_roles.review.sandboxes.cow.allow_jj", 0, "allow_jj"},
		{"rpc_roles.exec.sandboxes.readonly.git_dir_access", "write", "read-only sandbox"},
		{"rpc_roles.review.sandboxes.cow.allow_git_write", true, "allow_git_write requires"},
	} {
		rejected(t, tc.key, tc.v, tc.reason)
	}
	for _, key := range []string{"max_blob_bytes", "nested_shell_max_depth"} {
		for _, bad := range []any{true, 0, -1, 1.5, "1"} {
			rejected(t, "limits."+key, bad, "limits."+key)
		}
	}
}

func TestWorkerRequiresReadonly(t *testing.T) {
	for _, tc := range []struct {
		key string
		v   any
	}{
		{"sandboxes.readonly.root_access", "write"}, {"sandboxes.readonly.cwd_access", "write"},
		{"sandboxes.readonly.network_access", true}, {"sandboxes.readonly.private_tmp", true},
		{"rpc_roles.worker.sandboxes.readonly.git_dir_access", "read"},
		{"rpc_roles.worker.sandboxes.readonly.jj_dir_access", "read"},
		{"rpc_roles.worker.sandboxes.readonly.allow_git_write", true},
		{"rpc_roles.worker.sandboxes.readonly.allow_jj", true},
	} {
		rejected(t, tc.key, tc.v, "Worker requires readonly")
	}
}

func TestGuardDiagnostics(t *testing.T) {
	for _, tc := range []struct {
		raw      any
		expected string
	}{
		{"custom", "'custom'"}, {nil, "None"}, {true, "True"}, {false, "False"}, {3, "3"},
	} {
		_, err := Parse(edited(t, "sandboxes.readonly.root_access", tc.raw))
		if err == nil || err.Error() != "Invalid guard policy sandboxes.readonly.root_access: "+tc.expected {
			t.Errorf("root access %v: %v", tc.raw, err)
		}
	}
	rejected(t, "paths.worker_readonly_roots", nil, "paths.worker_readonly_roots")
	data := edited(t, "paths.worker_readonly_roots", nil)
	var policy map[string]any
	if err := json.Unmarshal(data, &policy); err != nil {
		t.Fatal(err)
	}
	policy["paths"].(map[string]any)["runs_root"] = ""
	data, err := json.Marshal(policy)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := Parse(data); err == nil || err.Error() != "Invalid guard policy paths.runs_root: expected trimmed non-empty string" {
		t.Fatalf("first invalid field: %v", err)
	}
}
