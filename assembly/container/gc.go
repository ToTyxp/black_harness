package container

import (
	"fmt"
	"maps"
	"slices"

	"bbx-go/contracts/primitives/runtimeenv"
)

// CollectGarbage uses the primary worktree for both sets of relay keys.
// A linked checkout may move independently of its branch instance.
func (rt *RuntimeContainer) CollectGarbage(repo string, apply bool) (map[string]any, error) {
	inventory, err := rt.OCC.GC(repo, apply, nil)
	if err != nil {
		return nil, err
	}
	primary, err := runtimeenv.ResolvePrimaryWorktree(runtimeenv.ResolveCanonicalPath(repo))
	if err != nil {
		return nil, err
	}
	instances, ok := inventory["sealed_instances"].([]string)
	if !ok {
		return nil, fmt.Errorf("expected sealed_instances from worktree GC")
	}
	keys := relayKeys(runtimeenv.ResolveCanonicalPath(primary), instances)
	result := maps.Clone(inventory)
	result["runner"], err = rt.Runner.GC(apply)
	if err != nil {
		return nil, err
	}
	result["relay"], err = rt.Relay.GC(apply, slices.Clone(keys), keys)
	if err != nil {
		return nil, err
	}
	return result, nil
}

func relayKeys(primary string, instances []string) []string {
	keys := make([]string, len(instances))
	for i, id := range instances {
		keys[i] = runtimeenv.LeadBindingKey(primary, id)
	}
	return keys
}
