package cli

import (
	"maps"
	"slices"

	"bbx-go/assembly/container"
	"bbx-go/assembly/defaults"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
)

func statusHistory(args grammar.Namespace) bool {
	return Text(args, "output_profile") == "cli" || Flag(args, "history")
}

// Global status cannot establish ownership of a repository session. Strip
// that identifier before the port projects the remaining public fields.
func publicPool(pool runner.PoolLiveSnapshot) (map[string]any, error) {
	pool.LiveTurns = slices.Clone(pool.LiveTurns)
	for i, row := range pool.LiveTurns {
		if _, scoped := row["repo"]; scoped {
			pool.LiveTurns[i] = maps.Clone(row)
			pool.LiveTurns[i]["session_id"] = nil
		}
	}
	view, err := pool.ToPublic()
	if err != nil {
		return nil, err
	}
	result, err := AsDict(view)
	if err == nil {
		result["reachable"] = pool.Reachable
	}
	return result, err
}

func probeStatus(rt *container.RuntimeContainer, args grammar.Namespace, payload map[string]any) (map[string]any, int, error) {
	probe, err := rt.Runner.Probe()
	if err != nil {
		return nil, 1, err
	}
	payload["ok"] = probe.OK
	payload["proxy_ok"] = probe.ProxyOK
	payload["codex_bin"] = probe.CodexBin
	payload["detail"] = probe.Detail
	payload["pool"] = nil
	if probe.Pool != nil {
		payload["pool"], err = publicPool(*probe.Pool)
		if err != nil {
			return nil, 1, err
		}
	}
	if Flag(args, "stats") {
		limit := defaults.StatusRecentLimit
		if statusHistory(args) {
			limit = ledger.DefaultSummaryLimit
		}
		stats, err := rt.Ledger.SummarizeRecent("", limit)
		if err != nil {
			return nil, 1, err
		}
		payload["ledger_stats"], err = AsDict(stats)
		if err != nil {
			return nil, 1, err
		}
	}
	if !probe.OK {
		return payload, 1, nil
	}
	return payload, 0, nil
}

func HandleStatus(rt *container.RuntimeContainer, args grammar.Namespace) (map[string]any, int, error) {
	result := map[string]any{"ok": true, "contract_version": grammar.ContractVersion}
	if Flag(args, "probe") || Flag(args, "stats") {
		return probeStatus(rt, args, result)
	}
	repo := OptionalText(args, "repo")
	if repo != nil {
		history := statusHistory(args)
		status, err := rt.OCC.Status(*repo, worktree.StatusOptions{
			RunID: OptionalText(args, "run_id"), SliceID: OptionalText(args, "slice_id"),
			Branch: OptionalText(args, "branch"), IncludeHistory: &history,
		})
		if err != nil {
			return nil, 1, err
		}
		maps.Copy(result, status)
	}
	if repo == nil || Flag(args, "pool") {
		pool, err := rt.Runner.ReadPoolLiveStatus()
		if err != nil {
			return nil, 1, err
		}
		result["pool"], err = publicPool(pool)
		if err != nil {
			return nil, 1, err
		}
	}
	return result, 0, nil
}
