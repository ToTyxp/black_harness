package worktree_occ

import (
	"fmt"
	"maps"
	"reflect"
	"slices"

	"bbx-go/vocab"
)

// An interrupted export can own an imported ref only after its exact attempt,
// lease and candidate have been proved. Failures leave that OID protected.
func (out gcReport) inspectInterrupted(repo string, runs []map[string]any, p gcPlan) {
	for _, run := range runs {
		items := run["slices"].(map[string]any)
		for _, sid := range slices.Sorted(maps.Keys(items)) {
			ref := ImportedRef(run["run_id"].(string), sid)
			owner := p.owners[ref]
			if !owner.disposed {
				continue
			}
			item := items[sid].(map[string]any)
			last := Latest(item)
			lease, _ := item["lease"].(map[string]any)
			state, _ := lease["state"].(string)
			pin, _ := last["pinned_oid"].(string)
			if last["state"] != "started" || pin == "" || !gcStopped(state, last) {
				continue
			}
			current, err := RefOID(repo, ref)
			if err == nil && current == pin {
				var oid string
				oid, err = gcProveImport(repo, run, item, last)
				if err == nil {
					owner.expected = append(owner.expected, oid)
					p.owners[ref] = owner
				}
			}
			if err != nil {
				out.add("warnings", map[string]any{"ref": ref, "detail": err.Error()})
			}
		}
	}
}

func gcProveImport(repo string, run, item, last map[string]any) (string, error) {
	leaseID, _ := last["lease_id"].(string)
	lease, err := RequireOwner(run, item, leaseID, "ABORTED")
	if err != nil {
		return "", err
	}
	budget, _ := last["budget"].(map[string]any)
	rounds, _ := item["rounds"].([]any)
	if last["spec_version"] == nil || last["spec"] == nil || budget["attempt_id"] == nil || last["round_id"] != fmt.Sprintf("r%d", len(rounds)) || last["generation"] != lease["generation"] ||
		budget["attempt_id"] != lease["attempt_id"] || last["spec_version"] != item["spec_version"] ||
		!reflect.DeepEqual(last["spec"], item["spec"]) {
		return "", vocab.NewError("gc", "CANDIDATE_MISMATCH", item["slice_id"].(string))
	}
	return AuditInterruptedExport(repo, run, item, last, "gc")
}
