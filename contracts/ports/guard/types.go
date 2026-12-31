package guard

import "bbx-go/contracts/policies/guardpolicy"

type TurnSandboxRequest struct {
	Role        guardpolicy.TurnRole    `json:"role"`
	Sandbox     guardpolicy.SandboxMode `json:"sandbox"`
	CWD         string                  `json:"cwd"`
	Repo        string                  `json:"repo"`
	ConfigDir   *string                 `json:"config_dir"`
	TurnTmp     *string                 `json:"turn_tmp"`
	CodexHome   *string                 `json:"codex_home"`
	CodexBin    *string                 `json:"codex_bin"`
	ProfileName string                  `json:"profile_name"`
}

type TurnSandboxPolicy struct {
	ProfileName   string                               `json:"profile_name"`
	PolicyID      string                               `json:"policy_id"`
	Role          guardpolicy.TurnRole                 `json:"role"`
	Sandbox       guardpolicy.SandboxMode              `json:"sandbox"`
	CWD           string                               `json:"cwd"`
	Repo          string                               `json:"repo"`
	TurnTmp       *string                              `json:"turn_tmp"`
	Filesystem    map[string]guardpolicy.SandboxAccess `json:"filesystem"`
	WritableRoots []string                             `json:"writable_roots"`
	DeniedRoots   []string                             `json:"denied_roots"`
	NetworkAccess bool                                 `json:"network_access"`
	EnvSet        map[string]string                    `json:"env_set"`
	GitDirAccess  guardpolicy.SandboxAccess            `json:"git_dir_access"`
	AllowGitWrite bool                                 `json:"allow_git_write"`
	AllowJJ       bool                                 `json:"allow_jj"`
}
