// Package catalog owns the model capabilities of one pool and one app-server.
package catalog

import (
	"context"
	"errors"
	"maps"
	"strings"
	"sync"
	"time"

	"bbx-go/boxes/codex_runner/appserver"
	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/boxes/codex_runner/modeltiers"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/runner"
)

type Caller interface {
	Call(context.Context, string, map[string]any) (map[string]any, error)
}

func IsMethodNotFoundError(err *appserver.RPCRejected) bool {
	payload, _ := err.Payload.(map[string]any)
	return payload["code"] == -32601 || payload["code"] == float64(-32601) || strings.Contains(strings.ToLower(err.Error()), "unknown method")
}

func ParseModelCatalog(entries any) (map[string]modeltiers.Set, *string) {
	result := make(map[string]modeltiers.Set)
	var selected *string
	list, _ := entries.([]any)
	for _, raw := range list {
		entry, _ := raw.(map[string]any)
		tiers := modeltiers.ModelTiers(entry)
		for _, key := range []string{"model", "id"} {
			id, _ := entry[key].(string)
			name := strings.TrimSpace(id)
			if name == "" {
				continue
			}
			if selected == nil && entry["isDefault"] == true {
				selected = &name
			}
			result[name] = tiers
		}
	}
	return result, selected
}

type refresh struct {
	done   chan struct{}
	cancel context.CancelFunc
}

type PoolCatalog struct {
	app                   Caller
	defaultModel          string
	timeout               time.Duration
	mu                    sync.Mutex
	active                *refresh
	unsupported           bool
	lastAttempt, loadedAt time.Time
	modelTiers            map[string]modeltiers.Set
	catalogDefault        *string
	blocked               map[string]map[string]time.Time
}

func New(app Caller, defaultModel *string) *PoolCatalog {
	p := &PoolCatalog{
		app:     app,
		timeout: time.Duration(modelpolicy.Default().Timeouts["model_catalog_sec"] * float64(time.Second)),
		blocked: make(map[string]map[string]time.Time),
	}
	if defaultModel != nil {
		p.defaultModel = *defaultModel
	}
	return p
}

func (p *PoolCatalog) Snapshot() (map[string]modeltiers.Set, *string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	result := make(map[string]modeltiers.Set)
	for key, tiers := range p.modelTiers {
		result[key] = maps.Clone(tiers)
	}
	if p.catalogDefault == nil {
		return result, nil
	}
	name := *p.catalogDefault
	return result, &name
}

func (p *PoolCatalog) RecordUnsupportedTier(modelKey, tier string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.blocked[modelKey] == nil {
		p.blocked[modelKey] = make(map[string]time.Time)
	}
	p.blocked[modelKey][tier] = time.Now().Add(runner.ServiceTierFallbackTTLSec * time.Second)
}

func (p *PoolCatalog) ActiveUnsupportedTiers() map[string]modeltiers.Set {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.activeAt(time.Now())
}

func (p *PoolCatalog) activeAt(now time.Time) map[string]modeltiers.Set {
	active := make(map[string]modeltiers.Set)
	for name, entries := range p.blocked {
		live := modeltiers.Set{}
		for tier, until := range entries {
			if until.After(now) {
				live[tier] = struct{}{}
			} else {
				delete(entries, tier)
			}
		}
		if len(live) == 0 {
			delete(p.blocked, name)
		} else {
			active[name] = live
		}
	}
	return active
}

func (p *PoolCatalog) needsRefresh(model *string, now time.Time) bool {
	if p.unsupported || now.Sub(p.lastAttempt) < runner.ModelCatalogRetryCooldownSec*time.Second {
		return false
	}
	if p.loadedAt.IsZero() {
		return true
	}
	target := p.defaultModel
	if model != nil && *model != "" {
		target = *model
	}
	if target == "" && p.catalogDefault != nil {
		target = *p.catalogDefault
	}
	if target != "" && modeltiers.SupportsTier(p.modelTiers[target], modeltiers.PreferredTier()) {
		return false
	}
	return now.Sub(p.loadedAt) >= runner.ModelCatalogRefreshTTLSec*time.Second
}

// Each caller may stop waiting independently. The pool owns the shared fetch
// and cancels it on shutdown, or when its original catalog deadline expires.
func (p *PoolCatalog) EnsureModelCatalog(ctx context.Context, effectiveModel *string) error {
	p.mu.Lock()
	task := p.active
	if task == nil {
		now := time.Now()
		if !p.needsRefresh(effectiveModel, now) {
			p.mu.Unlock()
			return nil
		}
		p.lastAttempt = now
		fetchCtx, cancel := context.WithTimeout(context.Background(), p.timeout)
		task = &refresh{make(chan struct{}), cancel}
		p.active = task
		go p.refresh(fetchCtx, task)
	}
	p.mu.Unlock()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-task.done:
		return nil
	}
}

func (p *PoolCatalog) CloseCatalogRefresh() {
	p.mu.Lock()
	task := p.active
	p.mu.Unlock()
	if task != nil {
		task.cancel()
		<-task.done
	}
}

func (p *PoolCatalog) refresh(ctx context.Context, task *refresh) {
	defer task.cancel()
	merged, defaultModel, unsupported := p.fetch(ctx)
	p.mu.Lock()
	defer p.mu.Unlock()
	p.unsupported = unsupported
	if len(merged) > 0 && ctx.Err() == nil {
		p.modelTiers = merged
		p.catalogDefault = defaultModel
		p.loadedAt = time.Now()
		for key, tiers := range merged {
			for tier := range p.blocked[key] {
				if modeltiers.SupportsTier(tiers, tier) {
					delete(p.blocked[key], tier)
				}
			}
			if len(p.blocked[key]) == 0 {
				delete(p.blocked, key)
			}
		}
	}
	p.active = nil
	close(task.done)
}

// Never publish a partial page set. Unsupported model/list is permanent for
// this app, while transport failures permit a later refresh after cooldown.
func (p *PoolCatalog) fetch(ctx context.Context) (map[string]modeltiers.Set, *string, bool) {
	merged := make(map[string]modeltiers.Set)
	var selected *string
	var cursor string
	seen := make(map[string]bool)
	for i := 0; i < defaults.ModelCatalogMaxPages && ctx.Err() == nil; i++ {
		params := map[string]any{"includeHidden": true, "limit": defaults.ModelCatalogPageSize}
		if cursor != "" {
			params["cursor"] = cursor
		}
		page, err := p.app.Call(ctx, "model/list", params)
		if err != nil {
			var rejected *appserver.RPCRejected
			return nil, nil, errors.As(err, &rejected) && IsMethodNotFoundError(rejected)
		}
		entries, ok := page["data"].([]any)
		if !ok {
			break
		}
		tiers, def := ParseModelCatalog(entries)
		maps.Copy(merged, tiers)
		if selected == nil {
			selected = def
		}
		if page["nextCursor"] == nil {
			return merged, selected, false
		}
		cursor, _ = page["nextCursor"].(string)
		if cursor == "" || seen[cursor] {
			break
		}
		seen[cursor] = true
	}
	return nil, nil, false
}
