package runtimehook

import (
	"errors"
	"fmt"
	"io"
	"os"
	"regexp"
	"strings"

	"bbx-go/assembly/egress"
	"bbx-go/vocab"
)

const (
	preTool  = "PreToolUse"
	postTool = "PostToolUse"
	stop     = "Stop"
)

var negativeNumber = regexp.MustCompile(`^-([0-9]+|[0-9]*\.[0-9]+)$`)

func isFlag(value string) bool {
	return len(value) > 1 && value[0] == '-' && !negativeNumber.MatchString(value) && !strings.Contains(value, " ")
}

func hookEvent(args []string) (string, error) {
	event := ""
	var extra []string
	for i := 0; i < len(args); i++ {
		arg := args[i]
		if arg == "--" {
			extra = append(extra, args[i:]...)
			break
		}
		switch {
		case arg == "--event":
			i++
			if i == len(args) || isFlag(args[i]) {
				return "", errors.New("argument --event: expected one argument")
			}
			event = args[i]
		case strings.HasPrefix(arg, "--event="):
			event = strings.TrimPrefix(arg, "--event=")
		default:
			extra = append(extra, arg)
			continue
		}
		switch event {
		case preTool, postTool, stop:
		default:
			return "", fmt.Errorf("argument --event: invalid choice: %s (choose from '%s', '%s', '%s')", vocab.QuoteDiagnostic(event), preTool, postTool, stop)
		}
	}
	if event == "" {
		return "", errors.New("the following arguments are required: --event")
	}
	if len(extra) > 0 {
		return "", errors.New("unrecognized arguments: " + strings.Join(extra, " "))
	}
	return event, nil
}

func hookErrorKind(err error) string {
	var domain *vocab.BbxError
	var path *os.PathError
	switch {
	case errors.As(err, &domain):
		return "BbxError"
	case errors.As(err, &path):
		return meterError(path)
	default:
		return "RuntimeError"
	}
}

// Run parses the event before constructing any runtime dependencies.
// Stop is best effort. Post-tool errors propagate without writing a decision.
func Run(args []string, in io.Reader, out io.Writer, build func() (Runtime, error)) error {
	event, err := hookEvent(args)
	if err != nil {
		return egress.EmitHookJSON(out, deny(err.Error()), true)
	}
	rt, err := build()
	var raw []byte
	if err == nil {
		raw, err = io.ReadAll(in)
	}
	if err == nil {
		switch event {
		case stop:
			HandleStop(string(raw), rt)
			return nil
		case postTool:
			return HandlePostToolUse(string(raw), rt)
		case preTool:
			var answer map[string]any
			answer, err = HandlePreToolUse(string(raw), rt)
			if err == nil {
				return egress.EmitHookJSON(out, answer, true)
			}
		}
	}
	switch event {
	case stop:
		return nil
	case postTool:
		return err
	}
	return egress.EmitHookJSON(out, deny(preTool+" failed ("+hookErrorKind(err)+")"), true)
}
