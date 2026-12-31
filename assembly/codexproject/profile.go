// Package codexproject owns only the project-local hook pair. Codex and its
// user retain ownership of hook approval and trust.
package codexproject

import (
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"strings"

	"bbx-go/assembly/defaults"
	"bbx-go/contracts/primitives/jsonstrict"
)

const (
	Hooks          = ".codex/hooks.json"
	Entry          = "bbx-runtime/bin/bbx-codex-hook"
	Prompt         = "bbx-conductor/prompts/CODEX.md"
	SessionStart   = "SessionStart"
	PreToolUse     = "PreToolUse"
	sessionMatcher = "^(startup|resume|compact|clear|fork)$"
)

var safeOperand = regexp.MustCompile("^[A-Za-z0-9_@%+=:,./-]+$")

func quote(raw string) string {
	if safeOperand.MatchString(raw) {
		return raw
	}
	return "'" + strings.ReplaceAll(raw, "'", `'"'"'`) + "'"
}

func ProjectHooks(repo, current string) map[string]any {
	group := func(event string, timeout int) map[string]any {
		command := quote(filepath.Join(current, Entry)) + " --event " + event + " --repo " + quote(repo)
		return map[string]any{"hooks": []any{map[string]any{"type": "command", "command": command, "timeout": timeout}}}
	}
	start := group(SessionStart, defaults.HookTimeoutSec)
	start["matcher"] = sessionMatcher
	return map[string]any{SessionStart: start, PreToolUse: group(PreToolUse, defaults.CodexGuardTimeoutSec)}
}

// MainCheckout stops at the nearest Git marker, including a nested file or link.
func MainCheckout(repo, cwd string) bool {
	repo = filepath.Clean(repo)
	rel, err := filepath.Rel(repo, cwd)
	if err != nil || !filepath.IsLocal(rel) {
		return false
	}
	for dir := filepath.Clean(cwd); ; dir = filepath.Dir(dir) {
		marker, err := os.Lstat(filepath.Join(dir, ".git"))
		if err == nil {
			return dir == repo && marker.IsDir()
		}
		if dir == repo || dir == filepath.Dir(dir) || !os.IsNotExist(err) {
			return false
		}
	}
}

func ParseConfig(raw []byte) (map[string]any, error) {
	if raw == nil {
		return map[string]any{}, nil
	}
	data, err := jsonstrict.Decode(raw)
	if err != nil {
		return nil, err
	}
	cfg, ok := data.(map[string]any)
	_, present := cfg["hooks"]
	if _, object := cfg["hooks"].(map[string]any); !ok || present && !object {
		return nil, errors.New("Invalid hook configuration")
	}
	return cfg, nil
}

func readLocal(path string) ([]byte, error) {
	parent, err := os.Lstat(filepath.Dir(path))
	if err == nil && !parent.IsDir() {
		return nil, fmt.Errorf("Refusing symlink or non-file: %s", path)
	}
	info, err := os.Lstat(path)
	if os.IsNotExist(err) {
		return nil, nil
	}
	if err != nil || !info.Mode().IsRegular() {
		return nil, fmt.Errorf("Refusing symlink or non-file: %s", path)
	}
	return os.ReadFile(path)
}

// Only the generated executable, repo and timeout may drift. Match both
// operands by their generated quoting, without evaluating a command.
func managedGroup(event string, row, item map[string]any, expected any) bool {
	if expected == nil || len(row["hooks"].([]any)) != 1 || item["type"] != "command" || len(item) != 3 {
		return false
	}
	if _, hasTimeout := item["timeout"]; !hasTimeout {
		return false
	}
	command, _ := item["command"].(string)
	left, right, ok := strings.Cut(command, " --event "+event+" --repo ")
	if !ok {
		return false
	}
	program := unquote(left)
	repo := unquote(right)
	if !filepath.IsAbs(program) || !strings.HasSuffix(program, "/"+Entry) || !filepath.IsAbs(repo) {
		return false
	}
	template := expected.(map[string]any)
	normalized := maps.Clone(row)
	normalized["hooks"] = template["hooks"]
	return reflect.DeepEqual(normalized, template)
}

func unquote(raw string) string {
	value := raw
	if len(raw) >= 2 && raw[0] == '\'' && raw[len(raw)-1] == '\'' {
		value = strings.ReplaceAll(raw[1:len(raw)-1], `'"'"'`, "'")
	}
	if quote(value) != raw {
		return ""
	}
	return value
}

func inspect(hooks, groups map[string]any, repair bool) (bool, bool, error) {
	found := map[string]bool{}
	repaired := false
	for event, raw := range hooks {
		rows, ok := raw.([]any)
		if !ok {
			return false, false, fmt.Errorf("Invalid hook list: %s", event)
		}
		for i, rawRow := range rows {
			row, _ := rawRow.(map[string]any)
			items, ok := row["hooks"].([]any)
			if !ok {
				return false, false, fmt.Errorf("Invalid hook group: %s", event)
			}
			for _, entry := range items {
				item, ok := entry.(map[string]any)
				if !ok {
					return false, false, fmt.Errorf("Invalid hook entry: %s", event)
				}
				command := fmt.Sprint(item["command"])
				if strings.Contains(command, "bbx-runtime/assembly/codex_hook.py") {
					return false, false, fmt.Errorf("Conflicting BBX hook: %s", event)
				}
				if !strings.Contains(command, Entry) {
					continue
				}
				expected := groups[event]
				matches := reflect.DeepEqual(row, expected)
				if found[event] || !matches && (!repair || !managedGroup(event, row, item, expected)) {
					return false, false, fmt.Errorf("Conflicting BBX hook: %s", event)
				}
				if !matches {
					rows[i] = expected
					repaired = true
				}
				found[event] = true
			}
		}
	}
	if len(found) > 0 && len(found) != len(groups) {
		return false, false, errors.New("Incomplete BBX hook pair")
	}
	return len(found) > 0, repaired, nil
}

func IsEnabled(repo, current string) bool {
	if !MainCheckout(repo, repo) {
		return false
	}
	raw, err := readLocal(filepath.Join(repo, Hooks))
	if err != nil {
		return false
	}
	cfg, err := ParseConfig(raw)
	if err != nil {
		return false
	}
	hooks, _ := cfg["hooks"].(map[string]any)
	enabled, _, err := inspect(hooks, ProjectHooks(repo, current), false)
	return err == nil && enabled
}
