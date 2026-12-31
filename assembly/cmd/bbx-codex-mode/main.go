// Command bbx-codex-mode maintains the local project's BBX hook registration.
package main

import (
	"fmt"
	"io"
	"os"
	"strings"

	"bbx-go/assembly/codexproject"
	"bbx-go/assembly/egress"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

func main() { launch(os.Args[1:], os.Stdout, os.Stderr, os.Exit) }

func parse(args []string) (string, string, string) {
	var operands, extra []string
	flags := true
	for _, arg := range args {
		if flags && arg == "--" {
			flags = false
			continue
		}
		if len(operands) == 2 || flags && len(arg) > 1 && strings.HasPrefix(arg, "-") {
			extra = append(extra, arg)
			continue
		}
		operands = append(operands, arg)
	}
	if len(operands) == 0 {
		return "", "", "the following arguments are required: action, repo"
	}
	action := operands[0]
	switch action {
	case "enable", "disable", "status":
	default:
		return "", "", fmt.Sprintf("argument action: invalid choice: %s (choose from 'enable', 'disable', 'status')", vocab.QuoteDiagnostic(action))
	}
	if len(operands) == 1 {
		return "", "", "the following arguments are required: repo"
	}
	if len(extra) > 0 {
		return "", "", "unrecognized arguments: " + strings.Join(extra, " ")
	}
	return action, operands[1], ""
}

func failure(diag io.Writer, message string) {
	egress.EmitDiagStderr(diag, jsonstrict.Object{{Key: "ok", Value: false}, {Key: "error", Value: message}}, true)
}

func launch(args []string, out, diag io.Writer, exit func(int)) {
	action, repo, message := parse(args)
	if message != "" {
		failure(diag, message)
		exit(2)
		return
	}
	result, err := codexproject.Manage(action, repo)
	if err != nil {
		failure(diag, err.Error())
		exit(1)
		return
	}
	var ordered jsonstrict.Object
	for _, name := range []string{"ok", "repo", "enabled", "changed", "release_ready", "trust"} {
		ordered = append(ordered, jsonstrict.Field{Key: name, Value: result[name]})
	}
	if err := egress.EmitHookJSON(out, ordered, false); err != nil {
		exit(1)
	}
}
