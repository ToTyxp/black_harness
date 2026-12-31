package cli

import (
	"maps"
	"time"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/ledger"
)

func deliveryEvent(action, repo string, started time.Time) ledger.FactEventInput {
	event := ledger.NewFactEventInput("worktree_occ", action, 0)
	event.Workspace, event.Repo = repo, repo
	event.DurationMS = int(time.Since(started).Milliseconds())
	return event
}

// A diagnostic write cannot reverse an already committed delivery.
func deliveryResult(rt *container.RuntimeContainer, body map[string]any, event ledger.FactEventInput) map[string]any {
	result := map[string]any{"ok": true}
	maps.Copy(result, body)
	if id, _ := container.SafeAppendEvent(rt.Ledger, event); id != "" {
		result["preflight_event_id"] = id
	}
	return result
}

func HandleLandBatch(rt *container.RuntimeContainer, args grammar.Namespace) (map[string]any, int, error) {
	started := time.Now()
	repo := args.Values["repo"].(string)
	data, err := rt.OCC.LandBatch(repo, args.Values["run_id"].(string), args.Values["handoff"].(bool))
	if err != nil {
		return nil, 0, err
	}
	return deliveryResult(rt, data, deliveryEvent("land_batch", repo, started)), 0, nil
}
