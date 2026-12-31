package integration

import (
	"testing"

	"bbx-go/assembly/defaults"
	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/primitives/runtimeenv"
)

func TestAssemblyRuntimeDefaults(t *testing.T) {
	cfg, logs := runtimeenv.RuntimeDirs(map[string]string{})
	budget, err := mcp.DeriveTimeouts(mcp.DefaultTimeoutOptions())
	if err != nil || cfg != runtimeenv.DefaultConfigDir || logs != runtimeenv.DefaultLogDir || budget != defaults.MCPTimeouts() || budget.CallSec >= budget.HostSec {
		t.Fatalf("runtime config %q logs %q budget %+v error %v", cfg, logs, budget, err)
	}
}
