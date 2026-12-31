package guard

import (
	"errors"
	"fmt"
	"maps"
	"slices"
	"strconv"
	"strings"

	"bbx-go/contracts/policies/guardpolicy"
)

// NewTurnSandboxPolicy applies the Python constructor defaults. FromDict checks
// required wire fields separately, so a missing flag is never read as false.
func NewTurnSandboxPolicy(p TurnSandboxPolicy) (TurnSandboxPolicy, error) {
	if !slices.Contains(guardpolicy.ValidSandboxModes(), p.Sandbox) {
		return TurnSandboxPolicy{}, errors.New("Invalid sandbox for role")
	}
	if p.GitDirAccess == "" {
		p.GitDirAccess = "read"
	}
	p.Filesystem = detachMap(p.Filesystem)
	p.EnvSet = detachMap(p.EnvSet)
	p.WritableRoots = append([]string{}, p.WritableRoots...)
	p.DeniedRoots = append([]string{}, p.DeniedRoots...)
	if p.TurnTmp != nil {
		tmp := *p.TurnTmp
		p.TurnTmp = &tmp
	}
	return checkedPolicy(p)
}

func detachMap(src map[string]string) map[string]string {
	dst := make(map[string]string, len(src))
	maps.Copy(dst, src)
	return dst
}

func isReadonlyWorker(p TurnSandboxPolicy) bool {
	return p.Sandbox == "readonly" && !p.NetworkAccess && p.TurnTmp == nil && len(p.WritableRoots) == 0 &&
		!p.AllowGitWrite && !p.AllowJJ && p.GitDirAccess == "none" && !slices.Contains(slices.Collect(maps.Values(p.Filesystem)), "write")
}

func checkedPolicy(p TurnSandboxPolicy) (TurnSandboxPolicy, error) {
	if p.Role == "worker" && !isReadonlyWorker(p) {
		return TurnSandboxPolicy{}, errors.New("Invalid readonly worker policy")
	}
	return p, nil
}

func (p TurnSandboxPolicy) ToDict() map[string]any {
	var tmp any
	if p.TurnTmp != nil {
		tmp = *p.TurnTmp
	}
	return map[string]any{
		"profile_name": p.ProfileName, "policy_id": p.PolicyID, "role": p.Role,
		"sandbox": p.Sandbox, "cwd": p.CWD, "repo": p.Repo, "turn_tmp": tmp,
		"filesystem": detachMap(p.Filesystem), "writable_roots": append([]string{}, p.WritableRoots...),
		"denied_roots": append([]string{}, p.DeniedRoots...), "network_access": p.NetworkAccess,
		"env_set": detachMap(p.EnvSet), "git_dir_access": p.GitDirAccess,
		"allow_git_write": p.AllowGitWrite, "allow_jj": p.AllowJJ,
	}
}

// Diagnostics on the public wire include Python's spelling of scalar values.
func repr(value any) string {
	switch v := value.(type) {
	case nil:
		return "None"
	case bool:
		if v {
			return "True"
		}
		return "False"
	case string:
		quoted := strconv.Quote(v)
		if strings.Contains(v, "'") && !strings.Contains(v, "\"") {
			return quoted
		}
		s := strings.ReplaceAll(quoted[1:len(quoted)-1], `\"`, `"`)
		return "'" + strings.ReplaceAll(s, "'", `\'`) + "'"
	default:
		return fmt.Sprint(v)
	}
}

func object(value any) map[string]any {
	switch v := value.(type) {
	case map[string]any:
		return v
	case map[string]string:
		result := make(map[string]any, len(v))
		for k, s := range v {
			result[k] = s
		}
		return result
	default:
		return nil
	}
}

func roots(value any) []string {
	out := []string{}
	switch values := value.(type) {
	case []any:
		for _, item := range values {
			s, _ := item.(string)
			out = append(out, s)
		}
	case []string:
		out = append(out, values...)
	default:
		return nil
	}
	if slices.Contains(out, "") {
		return nil
	}
	return out
}

func TurnSandboxPolicyFromDict(raw any) (TurnSandboxPolicy, error) {
	data := object(raw)
	if data == nil {
		return TurnSandboxPolicy{}, errors.New("TurnSandboxPolicy payload must be an object")
	}
	var p TurnSandboxPolicy
	fields := p.ToDict()
	for k := range data {
		if _, ok := fields[k]; !ok {
			return TurnSandboxPolicy{}, errors.New("Unknown TurnSandboxPolicy fields")
		}
	}
	for _, f := range []struct {
		name    string
		target  *string
		choices []string
	}{
		{"role", &p.Role, guardpolicy.ValidTurnRoles()},
		{"sandbox", &p.Sandbox, guardpolicy.ValidSandboxModes()},
		{"git_dir_access", &p.GitDirAccess, guardpolicy.ValidSandboxAccess()},
	} {
		s, _ := data[f.name].(string)
		if !slices.Contains(f.choices, s) {
			return TurnSandboxPolicy{}, fmt.Errorf("Invalid TurnSandboxPolicy %s: %s", f.name, repr(data[f.name]))
		}
		*f.target = s
	}
	fs, env := object(data["filesystem"]), object(data["env_set"])
	if fs == nil || env == nil {
		return TurnSandboxPolicy{}, errors.New("TurnSandboxPolicy filesystem and env_set must be objects")
	}
	p.Filesystem = make(map[string]string, len(fs))
	for _, k := range slices.Sorted(maps.Keys(fs)) {
		s, _ := fs[k].(string)
		if k == "" || !slices.Contains(guardpolicy.ValidSandboxAccess(), s) {
			return TurnSandboxPolicy{}, fmt.Errorf("Invalid TurnSandboxPolicy filesystem entry: %s=%s", repr(k), repr(fs[k]))
		}
		p.Filesystem[k] = s
	}
	p.EnvSet = make(map[string]string, len(env))
	for _, k := range slices.Sorted(maps.Keys(env)) {
		s, ok := env[k].(string)
		if k == "" || !ok {
			return TurnSandboxPolicy{}, fmt.Errorf("Invalid TurnSandboxPolicy env_set entry: %s", repr(k))
		}
		p.EnvSet[k] = s
	}
	p.WritableRoots, p.DeniedRoots = roots(data["writable_roots"]), roots(data["denied_roots"])
	if p.WritableRoots == nil || p.DeniedRoots == nil {
		return TurnSandboxPolicy{}, errors.New("TurnSandboxPolicy roots must be lists of non-empty strings")
	}
	for _, f := range []struct {
		name   string
		target *bool
	}{
		{"network_access", &p.NetworkAccess}, {"allow_git_write", &p.AllowGitWrite}, {"allow_jj", &p.AllowJJ},
	} {
		b, ok := data[f.name].(bool)
		if !ok {
			return TurnSandboxPolicy{}, fmt.Errorf("TurnSandboxPolicy %s must be boolean", f.name)
		}
		*f.target = b
	}
	for _, f := range []struct {
		name   string
		target *string
	}{
		{"profile_name", &p.ProfileName}, {"policy_id", &p.PolicyID}, {"cwd", &p.CWD}, {"repo", &p.Repo},
	} {
		s, _ := data[f.name].(string)
		if s == "" {
			return TurnSandboxPolicy{}, fmt.Errorf("TurnSandboxPolicy %s must be a non-empty string", f.name)
		}
		*f.target = s
	}
	if v := data["turn_tmp"]; v != nil {
		s, _ := v.(string)
		if s == "" {
			return TurnSandboxPolicy{}, errors.New("TurnSandboxPolicy turn_tmp must be null or a non-empty string")
		}
		p.TurnTmp = &s
	}
	return checkedPolicy(p)
}
