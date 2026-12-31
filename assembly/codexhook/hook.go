// Package codexhook adds project-scoped checks to Codex. An empty response
// abstains from the decision and leaves all other host policies in force.
package codexhook

import (
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"

	"bbx-go/assembly/codexproject"
	"bbx-go/assembly/confirmation"
	"bbx-go/assembly/container"
	"bbx-go/assembly/egress"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/contracts/primitives/runtimeenv"
)

const failure = "BBX could not verify the project hook. Check the active release and project registration."

type Runtime struct {
	ConfigDir     string
	Guard         guard.SecurityGuardPort
	Ledger        ledger.FactLedgerPort
	BranchBinding guard.BranchBindingLookup
	Dialog        confirmation.Dialog
}

type object = map[string]any

func denied(reason string) object {
	return object{"hookSpecificOutput": object{"hookEventName": codexproject.PreToolUse, "permissionDecision": "deny", "permissionDecisionReason": reason}}
}

func fail(event string) object {
	if event == codexproject.SessionStart {
		return object{"systemMessage": failure}
	}
	return denied(failure)
}

func blank(text string) bool {
	return strings.TrimFunc(text, func(r rune) bool { return unicode.IsSpace(r) || r >= 0x1c && r <= 0x1f }) == ""
}

func nested(root, path string) bool {
	rel, err := filepath.Rel(root, path)
	return err == nil && filepath.IsLocal(rel)
}

func hasMarker(v any) bool {
	switch x := v.(type) {
	case []any:
		return len(x) > 0
	case object:
		return len(x) > 0
	}
	return v != nil && v != false && v != "" && v != 0 && v != 0.0
}

func childSession(payload object, config string) bool {
	if payload["source"] == "subagent" {
		return true
	}
	for _, marker := range []string{"agent_id", "agent_type", "parent_session_id", "parent_thread_id"} {
		if hasMarker(payload[marker]) {
			return true
		}
	}
	home := runtimeenv.ResolveHostHome(nil)
	return nested(config, runtimeenv.ResolveCodexHome("", home, nil))
}

func sessionStart(bundle string, source any, child bool) object {
	if child {
		return object{}
	}
	switch source {
	case "startup", "resume", "compact", "clear", "fork":
	default:
		return object{}
	}
	raw, err := os.ReadFile(filepath.Join(bundle, codexproject.Prompt))
	if err != nil || !utf8.Valid(raw) || blank(string(raw)) {
		return fail(codexproject.SessionStart)
	}
	text := strings.NewReplacer("\r\n", "\n", "\r", "\n").Replace(string(raw))
	return object{"hookSpecificOutput": object{"hookEventName": codexproject.SessionStart, "additionalContext": text}}
}

func requiresStructured(name string) bool {
	return name == "Bash" || name == "apply_patch" || strings.HasPrefix(name, "mcp__") || strings.HasPrefix(name, "bbx_")
}

func inspectTool(payload object, req guard.HostToolRequest, rt Runtime) object {
	name, _ := payload["tool_name"].(string)
	input, present := payload["tool_input"]
	if blank(name) || !present {
		return fail(codexproject.PreToolUse)
	}
	args, ok := input.(object)
	if !ok {
		if requiresStructured(name) {
			return denied("BBX requires a structured tool payload.")
		}
		return object{}
	}
	req.ToolName, req.Args = name, args
	verdict, err := rt.Guard.InspectCodexTool(req, req.Subagent, rt.BranchBinding)
	if err != nil {
		return fail(codexproject.PreToolUse)
	}
	if verdict.Action == "abstain" {
		return object{}
	}
	reason, _ := container.RecordHookVerdict(rt.Ledger, req, verdict, "codex", "BBX could not verify this tool.")
	if verdict.Action == "ask" || verdict.Action == "force_ask" {
		detail := name
		if name == "Bash" {
			detail, ok = args["command"].(string)
			if !ok {
				return fail(codexproject.PreToolUse)
			}
		}
		decision := rt.Dialog.ConfirmOperation(req.Workspace + "\n" + reason + "\n" + detail)
		if decision == confirmation.Approved {
			return object{}
		}
		return denied("BBX confirmation " + string(decision) + ". " + reason)
	}
	return denied(reason)
}

func physical(raw string) string {
	if !filepath.IsAbs(raw) {
		return ""
	}
	path, err := filepath.EvalSymlinks(raw)
	if err != nil {
		return ""
	}
	return runtimeenv.ResolveCanonicalPath(path)
}

func handle(event, repo, entry string, payload object, build func() (Runtime, error)) object {
	session, _ := payload["session_id"].(string)
	cwd, _ := payload["cwd"].(string)
	if payload["hook_event_name"] != event || blank(session) {
		return fail(event)
	}
	cwd, repo = physical(cwd), physical(repo)
	if cwd == "" || repo == "" || (nested(repo, cwd) && !codexproject.MainCheckout(repo, repo)) {
		return fail(event)
	}
	if !codexproject.MainCheckout(repo, cwd) {
		return object{}
	}
	entry = physical(entry)
	bundle := filepath.Dir(filepath.Dir(filepath.Dir(entry)))
	current := filepath.Join(filepath.Dir(bundle), "current")
	if entry == "" || physical(filepath.Join(current, codexproject.Entry)) != entry || !codexproject.IsEnabled(repo, current) {
		return fail(event)
	}
	rt, err := build()
	if err != nil {
		return fail(event)
	}
	child := childSession(payload, rt.ConfigDir)
	if event == codexproject.SessionStart {
		return sessionStart(bundle, payload["source"], child)
	}
	return inspectTool(payload, guard.HostToolRequest{CWD: cwd, Workspace: repo, ConversationID: session, Subagent: child}, rt)
}

var flag = regexp.MustCompile(`^--(repo|event)(=(.*))?$`)

func arguments(args []string) (event, repo string) {
	repoPresent := false
	for i := 0; i < len(args); i++ {
		match := flag.FindStringSubmatch(args[i])
		if match == nil {
			return "", ""
		}
		value := match[3]
		if match[2] == "" {
			i++
			if i >= len(args) || strings.HasPrefix(args[i], "-") {
				return "", ""
			}
			value = args[i]
		}
		if match[1] == "repo" {
			repoPresent = true
			repo = value
			continue
		}
		if value != codexproject.SessionStart && value != codexproject.PreToolUse {
			return "", ""
		}
		event = value
	}
	if !repoPresent {
		return "", ""
	}
	return event, repo
}

// Run reads a single hook request. Only a verified primary project and the
// current release can trigger construction of runtime capabilities.
func Run(args []string, in io.Reader, out io.Writer, entry string, build func() (Runtime, error)) error {
	event, repo := arguments(args)
	response := fail(event)
	if event != "" {
		data, err := jsonstrict.Read(in)
		if payload, ok := data.(object); err == nil && ok {
			response = handle(event, repo, entry, payload, build)
		}
	}
	return egress.EmitHookJSON(out, response, true)
}
