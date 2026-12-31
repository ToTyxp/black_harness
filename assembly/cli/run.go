package cli

import (
	"context"
	"errors"
	"io"
	"os/signal"
	"strings"
	"syscall"

	"bbx-go/assembly/container"
	"bbx-go/assembly/egress"
	runtimeledger "bbx-go/assembly/ledger"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

// Handler receives validated arguments, including output_profile. The
// composition root owns the command-to-handler mapping and runtime bindings.
type Handler func(context.Context, *container.RuntimeContainer, grammar.Namespace, io.Reader) (map[string]any, int, error)

func needsOCCWriter(args grammar.Namespace) bool {
	switch args.Command {
	case "status", "exec", "consult", "lead":
		return false
	case "gc":
		return args.Values["apply"] == true
	}
	return true
}

func cancelOnTerm(command string) bool {
	switch command {
	case "exec", "consult", "review", "run", "lead":
		return true
	}
	return false
}

func handle(ctx context.Context, rt *container.RuntimeContainer, args grammar.Namespace, in io.Reader, dispatch Handler) (map[string]any, int, error) {
	if needsOCCWriter(args) {
		lock, err := container.OpenOCCWriter(rt.ConfigDir, rt.SnapshotRoot)
		if err != nil {
			return nil, 0, err
		}
		if lock != nil {
			defer lock.Close()
		}
	}
	if !cancelOnTerm(args.Command) {
		return dispatch(ctx, rt, args, in)
	}
	cancelCtx, restore := signal.NotifyContext(ctx, syscall.SIGTERM)
	defer restore()
	turnCtx := runner.WithTurnCancelCheck(cancelCtx, func() bool { return cancelCtx.Err() != nil })
	payload, code, err := dispatch(turnCtx, rt, args, in)
	if args.Command == "lead" && turnCtx.Err() != nil {
		// Return only after the relay has unwound, while its binding is still owned.
		return nil, 128 + int(syscall.SIGTERM), nil
	}
	return payload, code, err
}

func rejectionRequired(err *vocab.BbxError, decoded bool) bool {
	if !decoded || err.ExitCode == 2 || err.Phase == "budget" || err.Phase == "spec" || err.Phase == "cli" {
		return true
	}
	switch err.Code {
	case "INVALID_SLICES", "INVALID_SLICE", "DUPLICATE_SLICE", "AMBIGUOUS_SPEC",
		"BAD_SLICE_ID", "BAD_RUN_ID", "BAD_BRANCH", "BAD_CHILD_BRANCH", "MAIN_BRANCH_DENY",
		"BAD_BASE_BRANCH", "BAD_BRANCH_CONTRACT", "BAD_COMMIT_OID":
		return true
	}
	return false
}

func failure(err error, args grammar.Namespace, rt *container.RuntimeContainer) (map[string]any, int) {
	var cause *vocab.BbxError
	if !errors.As(err, &cause) {
		return map[string]any{"ok": false, "phase": "internal", "code": "UNHANDLED_ERROR", "error": err.Error()}, 1
	}
	payload := cause.Payload()
	code := cause.ExitCode
	if code == 0 {
		code = 1
	}
	if rejectionRequired(cause, args.Values != nil) {
		var log ledger.FactLedgerPort
		if rt != nil {
			log = rt.Ledger
		}
		if log == nil {
			log = runtimeledger.New(runtimeenv.ResolveLogDir(nil))
		}
		repo, _ := args.Values["repo"].(string)
		id := container.RecordRejectionAt(log, cause.Code, repo, cause.Phase == "budget", code)
		if id != "" {
			payload["preflight_event_id"] = id
		}
	}
	return payload, code
}

func invalidArguments(message string) error {
	err := vocab.NewError("cli", "INVALID_ARGUMENTS", message)
	err.ExitCode = 2
	return err
}

// Preserve a strict JSON decoder's original code and location when it is
// the direct cause of a malformed command option.
func decodeArgs(parsed grammar.Namespace) (grammar.Namespace, error) {
	args, err := grammar.DecodeNamespace(parsed)
	var cause *vocab.BbxError
	if err != nil && !errors.As(err, &cause) {
		return grammar.Namespace{}, invalidArguments(err.Error())
	}
	return args, err
}

func exitStatus(code int) int {
	// No nonzero handler status may wrap to success at the process boundary.
	if code != 0 && code&255 == 0 {
		return 1
	}
	return code & 255
}

func emit(out io.Writer, payload map[string]any, profile, command string, status int) int {
	code := exitStatus(status)
	written, err := egress.EmitCLIReceipt(out, payload, profile, command, code)
	if err != nil {
		return 1
	}
	if !written {
		return 141
	}
	return code
}

// Run accepts a complete argv including the executable name. Help and invalid
// options return before constructing the runtime or opening any writer lock.
func Run(ctx context.Context, argv []string, in io.Reader, out io.Writer, build func(grammar.Namespace) (*container.RuntimeContainer, error), dispatch Handler) int {
	profile, err := runtimeenv.ConsumeOutputProfile(nil)
	command := "error"
	var args grammar.Namespace
	var rt *container.RuntimeContainer
	var payload map[string]any
	var code int
	if err != nil {
		profile = "cli"
	} else {
		var parsed grammar.Namespace
		parsed, err = grammar.Parse(argv)
		if err != nil {
			problem := err.(*grammar.ParseError)
			if problem.Code == 0 {
				if err = egress.EmitHookJSON(out, problem.Text, false); err != nil {
					return 141
				}
				return 0
			}
			_, message, _ := strings.Cut(problem.Text, ": error: ")
			err = invalidArguments(strings.TrimSuffix(message, "\n"))
		} else {
			command = parsed.Command
			args, err = decodeArgs(parsed)
		}
	}
	if err == nil {
		args.Values["output_profile"] = profile
		rt, err = build(args)
	}
	if err == nil {
		payload, code, err = handle(ctx, rt, args, in, dispatch)
		if command == "lead" && payload == nil && code == 128+int(syscall.SIGTERM) {
			return code
		}
	}
	if err != nil {
		payload, code = failure(err, args, rt)
	}
	return emit(out, payload, profile, command, code)
}
