// Package cli translates decoded arguments to the public runtime ports.
package cli

import (
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"unicode/utf8"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func cliInputError(phase, code, message string) *vocab.BbxError {
	err := vocab.NewError(phase, code, message)
	err.ExitCode = 2
	return err
}

func ReadStdinJSON(in io.Reader, phase string) (any, error) {
	data, err := io.ReadAll(in)
	if err != nil {
		return nil, cliInputError(phase, "INVALID_JSON", "Malformed JSON argument: "+err.Error())
	}
	return jsonstrict.Load(data, phase)
}

func ReadJSONFile(path, phase string) (any, error) {
	data, err := os.ReadFile(runtimeenv.ExpandHostPath(path, nil, ""))
	if err != nil {
		return nil, cliInputError(phase, "INVALID_JSON_FILE", path+": "+err.Error())
	}
	if !utf8.Valid(data) {
		return nil, cliInputError(phase, "INVALID_JSON_FILE", path+": invalid UTF-8")
	}
	return jsonstrict.Load(data, phase)
}

// Only nil denotes an omitted option in the decoded namespace.
func SourceFile(raw any, flag, phase string) (string, error) {
	if raw == nil {
		return "", nil
	}
	source, ok := raw.(string)
	if !ok {
		return "", cliInputError(phase, "INVALID_SOURCE_FILE", flag+" requires a file path.")
	}
	path := runtimeenv.ResolvePath(runtimeenv.ExpandHostPath(source, nil, ""))
	if info, err := os.Stat(path); err != nil || !info.Mode().IsRegular() {
		return "", cliInputError(phase, "SOURCE_FILE_NOT_FOUND", fmt.Sprintf("Missing %s file: %s", flag, path))
	}
	return path, nil
}

func ResolveAGYSession(raw any) (*string, error) {
	if raw == nil {
		return nil, nil
	}
	id, ok := raw.(string)
	if !ok {
		return nil, cliInputError("cli", "AGY_SESSION_NOT_FOUND", fmt.Sprintf("Missing AGY session directory: %v", raw))
	}
	path := container.FindAGYSession(id)
	if path == "" {
		return nil, cliInputError("cli", "AGY_SESSION_NOT_FOUND", "Missing AGY session directory: "+vocab.QuoteDiagnostic(id))
	}
	resolved := runtimeenv.ResolvePath(path)
	return &resolved, nil
}

func SessionFromPlan(plan, explicit *string) (*string, error) {
	var session *string
	if explicit != nil {
		resolved, err := ResolveAGYSession(*explicit)
		if err != nil {
			return nil, err
		}
		session = resolved
	}
	if plan == nil {
		return session, nil
	}
	brain := runtimeenv.ResolvePath(container.AGYBrainDir())
	relative, err := filepath.Rel(brain, *plan)
	if err != nil || !filepath.IsLocal(relative) {
		return session, nil
	}
	id, _, nested := strings.Cut(relative, string(filepath.Separator))
	if !nested {
		return session, nil
	}
	inferred, err := ResolveAGYSession(id)
	if err != nil {
		return nil, err
	}
	if session != nil && *session != *inferred {
		return nil, cliInputError("cli", "AGY_SESSION_MISMATCH", "The plan and --agy-session point to different sessions.")
	}
	return inferred, nil
}

func PrependAGYSessionGuidance(text, dir *string) *string {
	if dir == nil {
		return text
	}
	guidance := "Primary-source plan artifacts and scratch/ reports explicitly referenced under " + *dir +
		" are strictly read-only; never modify them or read .system_generated/logs/."
	if text != nil && *text != "" {
		guidance += "\n" + *text
	}
	return &guidance
}

func CheckHostPaths(rt *container.RuntimeContainer, phase string, values map[string]any) error {
	reason, err := rt.Guard.ValidateBBXPaths(phase, values, runtimeenv.ResolvePath("."), nil, false)
	if err != nil {
		return err
	}
	if reason != nil && *reason != "" {
		return cliInputError(phase, "HOST_PATH_DISALLOWED", *reason)
	}
	return nil
}

func CheckVerifiers(rt *container.RuntimeContainer, phase, repo string, values map[string]any) error {
	for _, command := range mcp.VerifyCommands(phase, values) {
		reason, err := rt.Guard.ValidateVerifyCommand(command, repo)
		if err != nil {
			return err
		}
		if reason != nil && *reason != "" {
			return cliInputError(phase, "VERIFY_CMD_DISALLOWED", *reason)
		}
	}
	return nil
}
