package securityguard

import (
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/contracts/primitives/runtimeenv"
)

func sandboxDirectory(raw, name string) (string, error) {
	if !filepath.IsAbs(raw) || strings.ContainsRune(raw, 0) {
		return "", fmt.Errorf("%s requires an absolute directory", name)
	}
	path := runtimeenv.ResolveCanonicalPath(raw)
	if path == "/" {
		return "", fmt.Errorf("%s cannot be the filesystem root", name)
	}
	return path, nil
}

func overlaps(left, right string) bool {
	l, err := PathForms(left)
	if err != nil {
		return true
	}
	r, err := PathForms(right)
	if err != nil {
		return true
	}
	for _, a := range l {
		for _, b := range r {
			x, y := pathrules.Fold(a), pathrules.Fold(b)
			if Within(x, y) || Within(y, x) {
				return true
			}
		}
	}
	return false
}

func hostReservations(home string) []string {
	paths := []string{runtimeenv.ResolveConfigDir(nil), runtimeenv.ResolveLogDir(nil), runtimeenv.ResolveReleasesDir(nil), runtimeenv.ResolvePluginsDir(nil)}
	if smoke := runtimeenv.ResolveSmokeTmpdir(nil); smoke != "" {
		paths = append(paths, smoke)
	}
	if binary := runtimeenv.ResolveRuntimeBinOverride(nil); binary != "" {
		paths = append(paths, runtimeenv.ExpandHostUser(binary, home))
	}
	if codex := runtimeenv.ResolveCodexBin(nil); strings.Contains(codex, "/") {
		paths = append(paths, codex)
	}
	return paths
}

func turnRoots(home, config string, req guard.TurnSandboxRequest) (denied, readonly map[string]struct{}, err error) {
	readonly, err = WorkerReadonlyPaths(home)
	if err != nil {
		return nil, nil, err
	}
	workerRepo := ""
	if req.Role == "worker" {
		workerRepo = req.Repo
	}
	denied, err = workerDeniedPaths(config, home, textValue(req.CodexHome), textValue(req.CodexBin), req.CWD, workerRepo)
	return denied, readonly, err
}

func privateTurnDirectory(req guard.TurnSandboxRequest, home, config string, denied, readonly map[string]struct{}) (string, error) {
	raw := textValue(req.TurnTmp)
	tmp, err := sandboxDirectory(raw, "turn_tmp")
	if err != nil {
		return "", err
	}
	const conflict = "turn_tmp overlaps a protected or shared directory"
	if shared := os.Getenv("TMPDIR"); shared != "" && tmp == runtimeenv.ResolveCanonicalPath(shared) {
		return "", errors.New(conflict)
	}
	reserved := hostReservations(home)
	reserved = append(reserved, runtimeenv.ExpandHostUser(guardpolicy.GetGuardPolicy().Paths.RunsRoot, home), config, textValue(req.CodexBin), req.CWD, req.Repo, "/tmp", "/private/tmp")
	reserved = append(reserved, slices.Collect(maps.Keys(denied))...)
	reserved = append(reserved, slices.Collect(maps.Keys(readonly))...)
	for _, root := range reserved {
		if root != "" && overlaps(raw, root) {
			return "", errors.New(conflict)
		}
	}
	return tmp, nil
}

func applyCheckoutPolicy(p *guard.TurnSandboxPolicy, template guardpolicy.SandboxTemplatePolicy, role guardpolicy.RPCRoleSandboxPolicy, denied, readonly map[string]struct{}) error {
	gitDir, jjDir := filepath.Join(p.CWD, ".git"), filepath.Join(p.CWD, ".jj")
	if p.Role == "worker" {
		if overlaps(p.CWD, p.Repo) || underRoot(p.CWD, denied) {
			return errors.New("Worker cwd must be isolated from checkouts and protected roots")
		}
		p.Filesystem[gitDir], p.Filesystem[jjDir] = role.GitDirAccess, role.JJDirAccess
	}
	if template.CWDAccess != template.RootAccess {
		p.Filesystem[p.CWD] = template.CWDAccess
	}
	if template.CWDAccess == "write" {
		if overlaps(p.CWD, p.Repo) {
			return errors.New("Writable checkout overlaps the host repository")
		}
		if underRoot(p.CWD, denied) || underRoot(p.CWD, readonly) {
			return errors.New("Writable checkout is under a protected root")
		}
		p.WritableRoots = append(p.WritableRoots, p.CWD)
		p.Filesystem[gitDir] = role.GitDirAccess
		if _, err := os.Lstat(jjDir); err == nil {
			p.Filesystem[jjDir] = role.JJDirAccess
		}
		for root := range readonly {
			if Within(root, p.CWD) {
				p.Filesystem[root] = "read"
			}
		}
	}
	return nil
}

// A more specific rule cannot reopen any descendant of a deny root.
func applyDeniedRoots(p *guard.TurnSandboxPolicy, role guardpolicy.RPCRoleSandboxPolicy, denied map[string]struct{}) {
	for path := range p.Filesystem {
		if path == ":root" {
			continue
		}
		for root := range denied {
			if Within(path, root) {
				delete(p.Filesystem, path)
				break
			}
		}
	}
	p.DeniedRoots = slices.Sorted(maps.Keys(denied))
	for _, root := range p.DeniedRoots {
		p.Filesystem[root] = "none"
	}
	gitDir := filepath.Join(p.CWD, ".git")
	if underRoot(gitDir, denied) || underRoot(runtimeenv.ResolvePath(gitDir), denied) {
		p.Filesystem[gitDir] = "none"
	}
	access, ok := p.Filesystem[gitDir]
	if !ok {
		access = role.GitDirAccess
	}
	p.GitDirAccess = access
	p.AllowGitWrite = role.AllowGitWrite && access == "write"
}

func ResolveTurnSandbox(req guard.TurnSandboxRequest) (guard.TurnSandboxPolicy, error) {
	var zero guard.TurnSandboxPolicy
	policy := guardpolicy.GetGuardPolicy()
	template, known := policy.Sandboxes[req.Sandbox]
	role, permitted := policy.RPCRoles[req.Role][req.Sandbox]
	if !known || !permitted {
		return zero, fmt.Errorf("Unsupported turn role/sandbox: %s/%s", req.Role, req.Sandbox)
	}
	home := runtimeenv.ResolveHostHome(nil)
	var err error
	req.CWD, err = sandboxDirectory(req.CWD, "cwd")
	if err != nil {
		return zero, err
	}
	req.Repo, err = sandboxDirectory(req.Repo, "repo")
	if err != nil {
		return zero, err
	}
	config := textValue(req.ConfigDir)
	if config != "" {
		config, err = sandboxDirectory(config, "config_dir")
		if err != nil {
			return zero, err
		}
	}
	denied, readonly, err := turnRoots(home, config, req)
	if err != nil {
		return zero, err
	}
	if req.ProfileName == "" {
		req.ProfileName = "bbx_" + req.Role + "_" + req.Sandbox
	}
	p := guard.TurnSandboxPolicy{
		ProfileName: req.ProfileName, PolicyID: role.PolicyID(), Role: req.Role, Sandbox: req.Sandbox,
		CWD: req.CWD, Repo: req.Repo, Filesystem: map[string]string{":root": template.RootAccess},
		NetworkAccess: template.NetworkAccess, EnvSet: maps.Clone(template.EnvSet), AllowJJ: role.AllowJJ,
	}
	if err := applyCheckoutPolicy(&p, template, role, denied, readonly); err != nil {
		return zero, err
	}
	if template.PrivateTmp {
		tmp, err := privateTurnDirectory(req, home, config, denied, readonly)
		if err != nil {
			return zero, err
		}
		p.TurnTmp = &tmp
		p.WritableRoots = append(p.WritableRoots, tmp)
		p.Filesystem[tmp] = "write"
		p.EnvSet["TMPDIR"] = tmp
		maps.Copy(p.EnvSet, runtimeenv.ToolchainEnv(tmp, nil))
	} else if textValue(req.TurnTmp) != "" {
		return zero, errors.New("This sandbox cannot use a writable turn_tmp")
	}
	applyDeniedRoots(&p, role, denied)
	return guard.NewTurnSandboxPolicy(p)
}
