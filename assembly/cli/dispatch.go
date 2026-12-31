package cli

import (
	"context"
	"io"
	"os"

	"bbx-go/assembly/container"
	"bbx-go/assembly/jobhost"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/worktree"
)

// Hand the detached host only the paths and process settings it needs.
// The launch port fixes the submitting snapshot, configuration and log paths.
func jobEnvironment() map[string]string {
	env := make(map[string]string)
	for _, key := range []string{
		"HOME", "PATH", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "TZ",
		"BBX_CACHE_DIR", "XDG_CACHE_HOME", "BBX_PROXY_HOST", "BBX_PROXY_PORT",
		"BBX_RELEASES_DIR", "BBX_PLUGINS_DIR", "CODEX_HOME", "CODEX_BIN",
	} {
		if v, ok := os.LookupEnv(key); ok {
			env[key] = v
		}
	}
	return env
}

func launchJobs(rt *container.RuntimeContainer, repo string, registration worktree.SubmitResult) (string, error) {
	return jobhost.LaunchJobs(jobhost.Runtime{
		ConfigDir: rt.ConfigDir, LogDir: rt.LogDir, SnapshotRoot: rt.SnapshotRoot,
		OpenWriter: container.OpenOCCWriter, OCC: rt.OCC, Env: jobEnvironment(),
	}, repo, registration)
}

type commandFunc func(*container.RuntimeContainer, grammar.Namespace) (map[string]any, int, error)

// These handlers consume the decoded arguments without borrowing stdin.
func commands() map[string]commandFunc {
	return map[string]commandFunc{
		"branch": HandleBranch, "delegate": HandleDelegate, "lead": HandleLead,
		"wait": HandleWait, "abort": HandleAbort, "review": HandleReview,
		"merge-main": HandleMergeMain, "merge-branch": HandleMergeBranch,
		"status": HandleStatus, "run": HandleRun, "reverify": HandleReverify,
		"recast": HandleRecast, "land-batch": HandleLandBatch, "gc": HandleGC,
	}
}

// Dispatch is the production Handler for Run. Only these four commands
// may consume standard input, after argument and profile decoding.
func Dispatch(ctx context.Context, rt *container.RuntimeContainer, args grammar.Namespace, in io.Reader) (map[string]any, int, error) {
	switch args.Command {
	case "submit":
		return HandleSubmit(rt, args, in, launchJobs)
	case "update-spec":
		return HandleUpdateSpec(rt, args, in)
	case "exec":
		return HandleExec(ctx, rt, args, in)
	case "consult":
		return HandleConsult(ctx, rt, args, in)
	}
	return commands()[args.Command](rt, args)
}
