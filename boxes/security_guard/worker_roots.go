package securityguard

import (
	"errors"
	"io"
	"maps"
	"os"
	"path/filepath"
	"strings"
	"syscall"

	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func pathSet(raw []string, home string) (map[string]struct{}, error) {
	result := map[string]struct{}{}
	for _, path := range raw {
		forms, err := PathForms(runtimeenv.ExpandHostUser(path, home))
		if err != nil {
			return nil, err
		}
		for _, form := range forms {
			result[form] = struct{}{}
		}
	}
	return result, nil
}

func WorkerReadonlyPaths(home string) (map[string]struct{}, error) {
	return pathSet(WorkerReadonlyRoots(), home)
}

func localDeniedPaths(config, checkout, home string) ([]string, error) {
	file, err := os.OpenFile(filepath.Join(config, vocab.ApprovalPolicyFilename), os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if os.IsNotExist(err) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil || !info.Mode().IsRegular() {
		return nil, errors.New("Approval policy must be a regular file")
	}
	return readDeniedPaths(file, checkout, home)
}

func readDeniedPaths(source io.Reader, checkout, home string) ([]string, error) {
	raw, err := io.ReadAll(io.LimitReader(source, ApprovalPolicyMaxBytes+1))
	if err != nil {
		return nil, err
	}
	if len(raw) > ApprovalPolicyMaxBytes {
		return nil, errors.New("Approval policy is too large")
	}
	value, err := jsonstrict.Decode(raw)
	if err != nil {
		return nil, errors.New("Invalid approval policy")
	}
	settings, isObject := value.(map[string]any)
	roots, present := settings["deny_roots"]
	if isObject && !present {
		return nil, nil
	}
	items, isList := roots.([]any)
	const invalid = "Invalid approval policy deny_roots"
	if !isList {
		return nil, errors.New(invalid)
	}
	var paths []string
	for _, item := range items {
		p, ok := item.(string)
		if !ok || strings.TrimSpace(p) == "" {
			return nil, errors.New(invalid)
		}
		absolute, err := Absolute(p, checkout, home)
		if err != nil {
			return nil, err
		}
		// Relative names cannot be frozen until a turn supplies its checkout.
		if filepath.IsAbs(absolute) {
			paths = append(paths, absolute)
		}
	}
	return paths, nil
}

func workerCheckoutDenials(repo, cwd string) ([]string, error) {
	parent := filepath.Dir(repo)
	entries, err := os.ReadDir(parent)
	if err != nil {
		return nil, err
	}
	denied := []string{repo}
	for _, entry := range entries {
		if !strings.HasPrefix(pathrules.Fold(entry.Name()), vocab.WorktreeRootPrefix) {
			continue
		}
		root := filepath.Join(parent, entry.Name())
		if cwd != filepath.Join(root, vocab.WorkerCWDDir) {
			denied = append(denied, root)
			continue
		}
		denied = append(denied, filepath.Join(root, vocab.ChildWorktreesDir))
		children, err := os.ReadDir(root)
		if err != nil {
			return nil, err
		}
		for _, child := range children {
			path := filepath.Join(root, child.Name())
			if path != cwd {
				denied = append(denied, path)
			}
		}
	}
	return denied, nil
}

func underRoot(path string, roots map[string]struct{}) bool {
	folded := pathrules.Fold(path)
	for root := range roots {
		if Within(folded, pathrules.Fold(root)) {
			return true
		}
	}
	return false
}

func validateCodexBin(bin, home string, pool, denied map[string]struct{}) error {
	executable := runtimeenv.ExpandHostUser(bin, home)
	forms, err := PathForms(executable)
	if err != nil {
		return err
	}
	parent, name := filepath.Split(executable)
	entry := filepath.Join(runtimeenv.ResolvePath(parent), name)
	for _, path := range append(forms, entry) {
		if underRoot(path, pool) {
			return errors.New("codex_bin and its target must be outside config_dir and the pool socket directory")
		}
	}
	variants, err := pathVariants(executable, false)
	if err != nil {
		return err
	}
	for _, path := range append(variants, entry) {
		if underRoot(path, denied) {
			return errors.New("codex_bin cannot override a denied Git directory, sensitive path or local deny root")
		}
	}
	return nil
}

func workerDeniedPaths(config, home, codexHome, codexBin, checkout, workerRepo string) (map[string]struct{}, error) {
	policy := guardpolicy.GetGuardPolicy().Paths
	raw := append(CredentialRoots(), CodexSensitivePaths()...)
	raw = append(raw, policy.WorkerDeniedRoots...)
	sources := []string{runtimeenv.ResolveCodexHome(codexHome, home, nil)}
	if codexHome != "" {
		sources = append(sources, runtimeenv.ExpandHostUser(codexHome, home))
	}
	for _, source := range sources {
		for _, entry := range policy.CodexHomeSensitiveEntries {
			raw = append(raw, filepath.Join(source, entry))
		}
	}
	if workerRepo != "" {
		more, err := workerCheckoutDenials(workerRepo, checkout)
		if err != nil {
			return nil, err
		}
		raw = append(raw, more...)
	}
	var pool map[string]struct{}
	if config != "" {
		socketDir := filepath.Dir(runtimeenv.ResolvePoolSocketPath(config, ""))
		var err error
		pool, err = pathSet([]string{config, socketDir}, home)
		if err != nil {
			return nil, err
		}
		extra, err := localDeniedPaths(config, checkout, home)
		if err != nil {
			return nil, err
		}
		raw = append(raw, extra...)
	}
	denied, err := pathSet(raw, home)
	if err != nil {
		return nil, err
	}
	maps.Copy(denied, pool)
	if codexBin != "" {
		if err := validateCodexBin(codexBin, home, pool, denied); err != nil {
			return nil, err
		}
	}
	return denied, nil
}

func textValue(s *string) string {
	if s == nil {
		return ""
	}
	return *s
}

func WorkerSeatbeltDeniedPaths(configDir, home *string) (map[string]struct{}, error) {
	if home == nil {
		resolved := runtimeenv.ResolveHostHome(nil)
		home = &resolved
	}
	return workerDeniedPaths(textValue(configDir), *home, "", "", "", "")
}
