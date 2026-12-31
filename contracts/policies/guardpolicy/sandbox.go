package guardpolicy

import (
	"fmt"
	"maps"
	"slices"

	"bbx-go/contracts/primitives/schema"
	"bbx-go/vocab"
)

func access(value any, field string) (SandboxAccess, error) {
	a, ok := value.(string)
	if !ok || !slices.Contains(ValidSandboxAccess(), a) {
		return "", fmt.Errorf("Invalid guard policy %s: %s", field, diagnostic(value))
	}
	return a, nil
}

func boolean(value any, field string) (bool, error) {
	b, ok := value.(bool)
	if !ok {
		return false, fmt.Errorf("Invalid guard policy %s: expected boolean", field)
	}
	return b, nil
}

func sandboxEnvironment(raw any, field string) (map[string]string, error) {
	obj, ok := raw.(map[string]any)
	if !ok {
		return nil, fmt.Errorf("Invalid guard policy %s: expected JSON object", field)
	}
	env := make(map[string]string)
	for _, key := range slices.Sorted(maps.Keys(obj)) {
		if _, err := schema.NonEmptyStr(key, "guard policy "+field); err != nil {
			return nil, err
		}
		value, err := schema.NonEmptyStr(obj[key], "guard policy "+field+"."+key)
		if err != nil {
			return nil, err
		}
		env[key] = value
	}
	return env, nil
}

func parseSandboxes(raw any) (map[string]SandboxTemplatePolicy, error) {
	obj, err := schema.CheckKeys(raw, ValidSandboxModes(), "guard policy sandboxes")
	if err != nil {
		return nil, err
	}
	result := make(map[string]SandboxTemplatePolicy)
	for _, name := range ValidSandboxModes() {
		field := "sandboxes." + name
		entry, err := schema.CheckKeys(obj[name], []string{"root_access", "cwd_access", "private_tmp", "network_access", "env_set"}, "guard policy "+field)
		if err != nil {
			return nil, err
		}
		box := SandboxTemplatePolicy{Name: name}
		box.EnvSet, err = sandboxEnvironment(entry["env_set"], field+".env_set")
		if err != nil {
			return nil, err
		}
		box.RootAccess, err = access(entry["root_access"], field+".root_access")
		if err != nil {
			return nil, err
		}
		box.CWDAccess, err = access(entry["cwd_access"], field+".cwd_access")
		if err != nil {
			return nil, err
		}
		box.PrivateTmp, err = boolean(entry["private_tmp"], field+".private_tmp")
		if err != nil {
			return nil, err
		}
		box.NetworkAccess, err = boolean(entry["network_access"], field+".network_access")
		if err != nil {
			return nil, err
		}
		result[name] = box
	}
	return result, nil
}

func workerReadonly(box SandboxTemplatePolicy, rule RPCRoleSandboxPolicy) bool {
	return box.CWDAccess != "write" && box.RootAccess != "write" && !box.PrivateTmp && !box.NetworkAccess &&
		rule.GitDirAccess == "none" && rule.JJDirAccess == "none" && !rule.AllowGitWrite && !rule.AllowJJ
}

func parseRoleSandbox(raw any, role string, box SandboxTemplatePolicy) (RPCRoleSandboxPolicy, error) {
	field := "rpc_roles." + role + ".sandboxes." + box.Name
	obj, err := schema.CheckKeys(raw, []string{"git_dir_access", "jj_dir_access", "allow_git_write", "allow_jj"}, "guard policy "+field)
	if err != nil {
		return RPCRoleSandboxPolicy{}, err
	}
	rule := RPCRoleSandboxPolicy{Role: role, Sandbox: box.Name}
	rule.GitDirAccess, err = access(obj["git_dir_access"], field+".git_dir_access")
	if err != nil {
		return RPCRoleSandboxPolicy{}, err
	}
	rule.JJDirAccess, err = access(obj["jj_dir_access"], field+".jj_dir_access")
	if err != nil {
		return RPCRoleSandboxPolicy{}, err
	}
	rule.AllowGitWrite, err = boolean(obj["allow_git_write"], field+".allow_git_write")
	if err != nil {
		return RPCRoleSandboxPolicy{}, err
	}
	rule.AllowJJ, err = boolean(obj["allow_jj"], field+".allow_jj")
	if err != nil {
		return RPCRoleSandboxPolicy{}, err
	}
	if role == "worker" && !workerReadonly(box, rule) {
		return RPCRoleSandboxPolicy{}, fmt.Errorf("Worker requires readonly access without network or repository metadata")
	}
	if box.CWDAccess != "write" && (rule.GitDirAccess == "write" || rule.AllowGitWrite) {
		return RPCRoleSandboxPolicy{}, fmt.Errorf("Inconsistent guard policy %s: read-only sandbox cannot grant Git write access", field)
	}
	if rule.GitDirAccess != "write" && rule.AllowGitWrite {
		return RPCRoleSandboxPolicy{}, fmt.Errorf("Inconsistent guard policy %s: allow_git_write requires git_dir_access='write'", field)
	}
	return rule, nil
}

func parseRPCRoles(raw any, boxes map[string]SandboxTemplatePolicy) (map[string]map[string]RPCRoleSandboxPolicy, error) {
	obj, err := schema.CheckKeys(raw, ValidTurnRoles(), "guard policy rpc_roles")
	if err != nil {
		return nil, err
	}
	roles := make(map[string]map[string]RPCRoleSandboxPolicy)
	for _, name := range ValidTurnRoles() {
		field := "guard policy rpc_roles." + name
		entry, err := schema.CheckKeys(obj[name], []string{"sandboxes"}, field)
		if err != nil {
			return nil, err
		}
		allowed, ok := entry["sandboxes"].(map[string]any)
		if !ok || len(allowed) == 0 {
			return nil, fmt.Errorf("Invalid %s.sandboxes: expected non-empty object", field)
		}
		if _, readonly := allowed["readonly"]; name == "worker" && (len(allowed) != 1 || !readonly) {
			return nil, fmt.Errorf("Worker requires exactly the readonly sandbox")
		}
		rules := make(map[string]RPCRoleSandboxPolicy)
		for _, mode := range slices.Sorted(maps.Keys(allowed)) {
			box, ok := boxes[mode]
			if !ok {
				return nil, fmt.Errorf("Invalid %s.sandboxes.%s: unknown sandbox", field, mode)
			}
			rules[mode], err = parseRoleSandbox(allowed[mode], name, box)
			if err != nil {
				return nil, err
			}
		}
		roles[name] = rules
	}
	return roles, nil
}

func diagnostic(raw any) string {
	switch v := raw.(type) {
	case nil:
		return "None"
	case string:
		return vocab.QuoteDiagnostic(v)
	case bool:
		if v {
			return "True"
		}
		return "False"
	default:
		return fmt.Sprint(v)
	}
}
