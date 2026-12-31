package release

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
)

// Run binds the publish command to the launch owner supplied by assembly.
func Run(ctx context.Context, args []string, stdout, stderr io.Writer, drain Drain) int {
	var cfg ReleaseOptions
	flags := flag.NewFlagSet("bbx-release", flag.ContinueOnError)
	flags.SetOutput(stderr)
	flags.StringVar(&cfg.TargetSHA, "target-sha", "", "full commit ID (defaults to a clean main branch)")
	flags.StringVar(&cfg.ReleasesDir, "releases-dir", "", "immutable snapshots and current link")
	flags.StringVar(&cfg.PluginsDir, "plugins-dir", "", "host plugin links")
	flags.StringVar(&cfg.ConfigDir, "config-dir", "", "runtime configuration directory")
	var export string
	flags.Func("write-policy-dir", "export the embedded policies for a snapshot build", func(dir string) error {
		if dir == "" {
			return errors.New("missing policy directory")
		}
		export = dir
		return nil
	})
	if err := flags.Parse(args); err != nil {
		if errors.Is(err, flag.ErrHelp) {
			return 0
		}
		return 2
	}
	if flags.NArg() != 0 || export != "" && flags.NFlag() != 1 {
		fmt.Fprintln(stderr, "Unexpected release arguments")
		return 2
	}
	var err error
	if export != "" {
		err = ExportPolicies(export)
	} else {
		var result Receipt
		result, err = Publish(ctx, cfg, drain)
		if err == nil {
			if err := json.NewEncoder(stdout).Encode(result); err != nil {
				fmt.Fprintf(stderr, "Release %s published at %s. Writing the receipt failed (%v)\n", result.TargetSHA, result.Current, err)
				return 1
			}
		}
	}
	if err != nil {
		fmt.Fprintf(stderr, "Release transaction failed: %v\n", err)
		return 1
	}
	return 0
}
