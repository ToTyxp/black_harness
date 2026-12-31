package release

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"

	"bbx-go/assembly/defaults"
	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/policies/reviewpolicy"
	"bbx-go/contracts/primitives/runtimeenv"
)

// HostTimeoutProbe is a private, single-argument release protocol. The
// publisher cannot provide a policy path or change the bridge environment.
const HostTimeoutProbe = "--release-host-timeout"

type releasePolicies struct {
	model  modelpolicy.ModelPolicy
	review reviewpolicy.ReviewPolicy
	guard  guardpolicy.GuardPolicy
}

// Both processes check the on-disk inputs. A plausible response from an
// invalid executable must not excuse malformed or missing policy files.
func loadPolicies(root string) (releasePolicies, error) {
	for _, name := range []string{modelPolicyFile, reviewPolicyFile, guardPolicyFile} {
		path := filepath.Join(root, name)
		if info, err := os.Lstat(path); err != nil || !info.Mode().IsRegular() {
			return releasePolicies{}, fmt.Errorf("expected regular release policy %s", path)
		}
	}
	var p releasePolicies
	var err error
	p.model, err = modelpolicy.LoadModelPolicy(filepath.Join(root, modelPolicyFile))
	if err != nil {
		return p, err
	}
	p.review, err = reviewpolicy.LoadReviewPolicy(filepath.Join(root, reviewPolicyFile))
	if err != nil {
		return p, err
	}
	p.guard, err = guardpolicy.LoadGuardPolicy(filepath.Join(root, guardPolicyFile))
	return p, err
}

// ReleaseHostTimeout runs only in the target bbx-mcp. The target owns both
// the fixed limits and the formula, including startup and verification.
func ReleaseHostTimeout(entry string) (int, error) {
	path, err := filepath.EvalSymlinks(entry)
	if err != nil {
		return 0, err
	}
	root := filepath.Dir(filepath.Dir(path))
	if filepath.Base(root) != runtimeBundle || path != filepath.Join(root, "bin", "bbx-mcp") {
		return 0, fmt.Errorf("expected bbx-runtime/bin/bbx-mcp")
	}
	return localHostTimeout(root)
}

func localHostTimeout(root string) (int, error) {
	p, err := loadPolicies(root)
	if err != nil {
		return 0, err
	}
	opts := mcp.DefaultTimeoutOptions()
	opts.TurnSec = p.model.MaxTurnSec()
	opts.WorkerTurnSec = p.model.MaxWorkerTurnSec()
	opts.MaxContextRounds = p.model.WorkerContext.MaxContextRounds
	opts.CatalogSec = p.model.Timeouts["model_catalog_sec"]
	opts.DetachSec = p.model.Timeouts["detach_sec"]
	opts.Gate = &p.review.Preflight.GateExecution
	timeouts, err := mcp.DeriveTimeouts(opts)
	return timeouts.HostSec, err
}

func positiveTimeout(data []byte) (int, error) {
	s := strings.TrimSuffix(string(data), "\n")
	seconds, err := strconv.Atoi(s)
	if err != nil || seconds <= 0 || strconv.Itoa(seconds) != s {
		return 0, fmt.Errorf("expected a positive integer from bbx-mcp %s", HostTimeoutProbe)
	}
	return seconds, nil
}

func validExecutable(path string, readOnly bool) bool {
	if dir, err := os.Lstat(filepath.Dir(path)); err != nil || !dir.IsDir() {
		return false
	}
	info, err := os.Lstat(path)
	return err == nil && info.Mode().IsRegular() && info.Mode()&0111 != 0 && (!readOnly || info.Mode()&0222 == 0)
}

// Only the newly built executable is sealed here. Reuse never changes
// permissions or attempts to repair a damaged candidate.
func sealProbe(root string) error {
	entry := filepath.Join(root, "bin", "bbx-mcp")
	if !validExecutable(entry, false) {
		return fmt.Errorf("missing or non-executable release entry: %s", entry)
	}
	return os.Chmod(entry, 0555)
}

func probeTimeout(parent context.Context, runtime string) (int, error) {
	entry := filepath.Join(runtime, "bin", "bbx-mcp")
	if !validExecutable(entry, true) {
		return 0, fmt.Errorf("expected a read-only regular executable at %s", entry)
	}
	ctx, cancel := context.WithTimeout(parent, defaults.ReleaseCheckTimeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, entry, HostTimeoutProbe)
	cmd.Dir = runtime
	cmd.Env = []string{}
	data, err := output(cmd)
	if err != nil {
		return 0, fmt.Errorf("target MCP timeout: %w", err)
	}
	return positiveTimeout(data)
}

func targetPolicy(root string) (int, []string, error) {
	p, err := loadPolicies(root)
	if err != nil {
		return 0, nil, err
	}
	timeout, err := probeTimeout(context.Background(), runtimeenv.ResolvePath(root))
	return timeout, p.guard.HostConfirmation.ReleaseRuleFiles, err
}
