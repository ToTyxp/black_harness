package fact_ledger

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"os"
	"reflect"
	"slices"
	"strings"
	"time"
	"unicode/utf8"

	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

type FactLedger struct{ logDir string }

var _ ledger.FactLedgerPort = (*FactLedger)(nil)

func NewFactLedger(logDir string) *FactLedger { return &FactLedger{logDir: logDir} }

func encodeLocalPath(path string) any {
	if utf8.ValidString(path) {
		return path
	}
	return map[string]any{"fs_bytes_hex": hex.EncodeToString([]byte(path))}
}

func repoHash(e ledger.FactEventInput) string {
	repo := e.Repo
	if repo == "" {
		repo = e.Workspace
	}
	if repo == "" {
		return "unknown"
	}
	return "repo_" + digest([]byte(runtimeenv.ResolveCanonicalPath(repo)))[:12]
}

func buildRecord(e ledger.FactEventInput, action, key string, now time.Time) (string, map[string]any) {
	var random [6]byte
	rand.Read(random[:])
	id := "evt_" + now.Format("20060102") + "_" + hex.EncodeToString(random[:])
	timestamp := now.Format("2006-01-02T15:04:05.000000-07:00")
	record := map[string]any{
		"event_id": id, "ts": strings.Replace(timestamp, ".000000+00:00", "+00:00", 1),
		"ts_minute": now.Format("2006-01-02T15:04Z"), "repo_hash": repoHash(e),
		"component": enumValue(e.Component, ledger.IsValidComponent, "other"),
		"action":    action, "exit_code": e.ExitCode, "duration_ms": max(0, e.DurationMS),
		"is_anomaly": e.IsAnomaly, "anomaly_type": anomalyCode(e.AnomalyType, e.IsAnomaly),
	}
	if e.Provider != nil && ledger.IsValidProvider(*e.Provider) {
		record["provider"] = *e.Provider
	}
	if e.Metrics != nil {
		record["metrics"] = e.Metrics
	}
	if strings.HasPrefix(action, "delegate_") {
		projected := ToOutboundAllowlistRecord(record)
		projected["ts"] = record["ts"]
		projected["is_anomaly"] = record["anomaly_type"] != ledger.NoAnomaly
		projected["local_only"] = map[string]any{"workspace_hash": digest([]byte(e.Workspace))}
		record = projected
	} else {
		record["local_only"] = map[string]any{
			"workspace": encodeLocalPath(e.Workspace), "repo": encodeLocalPath(e.Repo),
			"transcript_path": encodeLocalPath(e.TranscriptPath),
			"conversation_id": e.ConversationID, "raw_diag": e.RawDiag,
		}
		if e.PreflightEventID != nil && *e.PreflightEventID != "" {
			record["preflight_event_id"] = *e.PreflightEventID
		}
		if e.CorrelationID != nil {
			record["correlation_id"] = *e.CorrelationID
		}
		if e.MergeTelemetry != nil {
			record["merge_telemetry"] = e.MergeTelemetry
		}
	}
	if key != "" {
		record["idempotency_key"] = key
	}
	return now.Format(time.DateOnly) + ".jsonl", record
}

func (l *FactLedger) AppendEvent(event ledger.FactEventInput) (vocab.EventID, error) {
	ids, err := l.append([]ledger.FactEventInput{event}, true)
	if err != nil {
		return "", err
	}
	return ids[0], nil
}

func (l *FactLedger) AppendEvents(events []ledger.FactEventInput) ([]vocab.EventID, error) {
	if len(events) == 0 {
		return []vocab.EventID{}, nil
	}
	return l.append(events, false)
}

func replay(idx *writeIndex, e ledger.FactEventInput, action string) (string, string, error) {
	delegation := strings.HasPrefix(action, "delegate_")
	if e.IdempotencyKey != nil {
		key := *e.IdempotencyKey
		if blank(key) {
			return "", "", errors.New("Expected a non-empty idempotency key")
		}
		if delegation {
			key = "delegate:" + digest([]byte(key))
		}
		key = referenceKey(key)
		id, err := idx.find(key, true, false)
		return id, key, err
	}
	if !delegation && e.PreflightEventID != nil && *e.PreflightEventID != "" {
		id, err := idx.find(referenceKey(*e.PreflightEventID), false, action == "turn_preflight")
		return id, "", err
	}
	return "", "", nil
}

func requiresReceipt(e ledger.FactEventInput) bool {
	return e.IdempotencyKey != nil || e.Action == "turn_preflight"
}

func (l *FactLedger) append(events []ledger.FactEventInput, single bool) ([]vocab.EventID, error) {
	ids := make([]vocab.EventID, 0, len(events))
	err := withEvents(l.logDir, true, func(dir *os.Root) error {
		idx := newWriteIndex(dir, single)
		batches := make(map[string][]map[string]any)
		var names []string
		for _, event := range events {
			action := enumValue(event.Action, ledger.IsValidAction, "other_tool")
			existing, key, err := replay(idx, event, action)
			if err != nil {
				return err
			}
			if existing != "" {
				ids = append(ids, vocab.EventID(existing))
				continue
			}
			name, record := buildRecord(event, action, key, time.Now().UTC())
			if batches[name] == nil {
				names = append(names, name)
			}
			batches[name] = append(batches[name], record)
			ids = append(ids, vocab.EventID(record["event_id"].(string)))
			idx.stage(name, record)
		}
		for _, name := range names {
			if err := appendRecords(dir, name, batches[name]); err != nil {
				return err
			}
		}
		return idx.publish()
	})
	if err != nil {
		if slices.ContainsFunc(events, requiresReceipt) {
			return nil, fmt.Errorf("%w: %w", vocab.NewError("ledger", "LEDGER_WRITE_FAILED", ""), err)
		}
		return nil, err
	}
	return ids, nil
}

func (l *FactLedger) HasPreflightEvent(ref string) (bool, error) {
	if ref == "" {
		return false, nil
	}
	var found bool
	err := withEvents(l.logDir, false, func(dir *os.Root) error {
		var err error
		found, err = hasReference(dir, ref)
		return err
	})
	return found, err
}

type average struct {
	sum   float64
	count int
}

func (a *average) include(value any) {
	switch n := value.(type) {
	case int:
		a.sum += float64(n)
	case float64:
		a.sum += n
	default:
		return
	}
	a.count++
}

func (a average) value() *float64 {
	if a.count == 0 {
		return nil
	}
	result := a.sum / float64(a.count)
	return &result
}

func (l *FactLedger) SummarizeRecent(workspace string, limit int) (ledger.LedgerStatsSummary, error) {
	stats := ledger.NewLedgerStatsSummary(0, 0)
	var tokens, cache average
	hash, path := digest([]byte(workspace)), encodeLocalPath(workspace)
	include := func(record map[string]any, _ int64) bool {
		local, _ := record["local_only"].(map[string]any)
		if workspace != "" && !reflect.DeepEqual(local["workspace"], path) && local["workspace_hash"] != hash {
			return true
		}
		stats.TotalEvents++
		projected := ToOutboundAllowlistRecord(record)
		if projected["anomaly_type"] != ledger.NoAnomaly {
			stats.AnomalyCount++
			if limit > 0 {
				stats.RecentAnomalies = append(stats.RecentAnomalies, projected)
				if len(stats.RecentAnomalies) > limit {
					stats.RecentAnomalies = stats.RecentAnomalies[1:]
				}
			}
		}
		metrics, _ := projected["metrics"].(map[string]any)
		tokens.include(metrics["tok_per_sec"])
		cache.include(metrics["cache_hit_rate"])
		return true
	}
	err := withEvents(l.logDir, false, func(dir *os.Root) error { return readDays(dir, include) })
	slices.Reverse(stats.RecentAnomalies)
	stats.AvgTokPerSec = tokens.value()
	stats.CacheHitRate = cache.value()
	return stats, err
}

func readDays(dir *os.Root, visit func(map[string]any, int64) bool) error {
	names, err := dailyFiles(dir)
	if err != nil {
		return err
	}
	for _, name := range names {
		if err := visitDay(dir, name, visit); err != nil {
			return err
		}
	}
	return nil
}
