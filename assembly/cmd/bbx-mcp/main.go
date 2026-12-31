// Command bbx-mcp serves the BBX tools over newline-delimited stdio JSON-RPC.
package main

import (
	"bytes"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"os/signal"
	"slices"
	"strings"
	"syscall"

	"bbx-go/assembly/container"
	"bbx-go/assembly/egress"
	"bbx-go/assembly/mcp"
	"bbx-go/assembly/release"
)

func main() {
	// Let the writer receive EPIPE so Serve can cancel and reap active jobs.
	brokenPipe := make(chan os.Signal, 1)
	signal.Notify(brokenPipe, syscall.SIGPIPE)
	defer signal.Stop(brokenPipe)
	launch(os.Args[1:], os.Stdin, os.Stdout, os.Stderr, os.Exit)
}

func launch(args []string, input *os.File, output, diagnostics io.Writer, exit func(int)) {
	code, err := run(args, input, output, diagnostics, os.Executable, os.Getwd)
	if err != nil {
		_ = egress.EmitDiagStderr(diagnostics, err.Error(), true)
	}
	if code != 0 {
		exit(code)
	}
}

func protocolVersion(args []string) (string, error) {
	protocols := mcp.ProtocolVersions()
	var buf bytes.Buffer
	flags := flag.NewFlagSet("bbx-mcp", flag.ContinueOnError)
	flags.SetOutput(&buf)
	version := flags.String("protocol-version", protocols[0], strings.Join(protocols, ", "))
	if err := flags.Parse(args); err != nil {
		return strings.TrimSpace(buf.String()), err
	}
	if flags.NArg() != 0 {
		return "", fmt.Errorf("bbx-mcp: unrecognized arguments: %s", strings.Join(flags.Args(), " "))
	}
	if !slices.Contains(protocols, *version) {
		return "", fmt.Errorf("bbx-mcp: argument --protocol-version: invalid choice: %q (choose from %s)", *version, strings.Join(protocols, ", "))
	}
	return *version, nil
}

func runtimeEnvironment() map[string]string {
	env := map[string]string{}
	for _, key := range []string{
		"PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "TZ",
		"BBX_PROXY_HOST", "BBX_PROXY_PORT", "XDG_CACHE_HOME",
		"BBX_RUNTIME_BIN", "BBX_CONFIG_DIR", "BBX_LOG_DIR", "BBX_RELEASES_DIR",
		"BBX_PLUGINS_DIR", "BBX_CACHE_DIR", "BBX_SMOKE_TMPDIR", "CODEX_HOME", "CODEX_BIN",
	} {
		if value, ok := os.LookupEnv(key); ok {
			env[key] = value
		}
	}
	return env
}

func run(args []string, input *os.File, output, diagnostics io.Writer, executable, cwd func() (string, error)) (int, error) {
	if len(args) == 1 && args[0] == release.HostTimeoutProbe {
		entry, err := executable()
		if err != nil {
			return 1, err
		}
		timeout, err := release.ReleaseHostTimeout(entry)
		if err != nil {
			return 1, err
		}
		if err := egress.EmitMCPFrame(output, timeout); err != nil {
			return 1, err
		}
		return 0, nil
	}
	version, err := protocolVersion(args)
	if errors.Is(err, flag.ErrHelp) {
		return 0, errors.New(version)
	}
	if err != nil {
		return 2, err
	}
	entry, err := executable()
	if err != nil {
		return 1, err
	}
	workspace, err := cwd()
	if err != nil {
		return 1, err
	}
	config := mcp.Config{Entry: entry, Workspace: workspace, Protocol: version, Env: runtimeEnvironment(), RecordRejection: container.RecordRejection}
	if err := mcp.Serve(config, input, output, diagnostics); err != nil {
		return 1, err
	}
	return 0, nil
}
