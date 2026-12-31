package catalog

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"reflect"
	"slices"
	"testing"
	"time"

	"bbx-go/boxes/codex_runner/appserver"
	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/boxes/codex_runner/modeltiers"
	"bbx-go/contracts/ports/runner"
)

type request func(context.Context, string, map[string]any) (map[string]any, error)

func (call request) Call(ctx context.Context, method string, params map[string]any) (map[string]any, error) {
	return call(ctx, method, params)
}

func TestRunnerCatalogContract(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/runnercatalog.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Entries any
			Tiers   map[string][]string
			Default *string
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatal("fixture", err)
	}
	for _, tc := range fixture.Cases {
		got, def := ParseModelCatalog(tc.Entries)
		if len(got) != len(tc.Tiers) || !reflect.DeepEqual(def, tc.Default) {
			t.Fatal(got, def)
		}
		for model, tiers := range tc.Tiers {
			slices.Sort(tiers)
			if values, ok := got[model]; !ok || !slices.Equal(tiers, slices.Sorted(maps.Keys(values))) {
				t.Fatal(model, got)
			}
		}
	}
}

func sample(model, tier string) map[string]any {
	return map[string]any{"data": []any{map[string]any{"model": model, "isDefault": true, "defaultServiceTier": tier}}}
}

func TestRunnerCatalogHandoff(t *testing.T) {
	var calls int
	var deadline time.Time
	app := request(func(ctx context.Context, method string, params map[string]any) (map[string]any, error) {
		calls++
		expires, ok := ctx.Deadline()
		if method != "model/list" || !ok || params["includeHidden"] != true || params["limit"] != defaults.ModelCatalogPageSize {
			t.Errorf("bad request %s %v", method, params)
		}
		if calls == 1 {
			deadline = expires
			if _, ok := params["cursor"]; ok {
				t.Error(params)
			}
			page := sample("first", "ultrafast")
			page["nextCursor"] = "page2"
			return page, nil
		}
		if params["cursor"] != "page2" || !deadline.Equal(expires) {
			t.Error("cursor/deadline mismatch", params)
		}
		return sample("second", "priority"), nil
	})
	p := New(app, nil)
	p.RecordUnsupportedTier("first", "ultrafast")
	p.RecordUnsupportedTier("second", "fast")
	p.RecordUnsupportedTier("second", "ultrafast")
	if err := p.EnsureModelCatalog(t.Context(), nil); err != nil {
		t.Fatal(err)
	}
	tiers, selected := p.Snapshot()
	if selected == nil || *selected != "first" || calls != 2 || !modeltiers.SupportsTier(tiers["second"], "fast") {
		t.Fatal(tiers, selected, calls)
	}
	blocked := p.ActiveUnsupportedTiers()
	if !reflect.DeepEqual(blocked, map[string]modeltiers.Set{"second": {"ultrafast": {}}}) {
		t.Fatal(blocked)
	}
	request := runner.TurnRequest{Model: selected}
	got := modeltiers.ResolveServiceTierCandidates(request.ServiceTier, request.Model, tiers, blocked, nil)
	if !slices.Equal(got, []string{"ultrafast"}) {
		t.Fatal(got)
	}
	delete(tiers["first"], "ultrafast")
	*selected = "changed"
	again, name := p.Snapshot()
	if *name != "first" || !modeltiers.SupportsTier(again["first"], "ultrafast") {
		t.Fatal("snapshot leaked")
	}
	if err := p.EnsureModelCatalog(t.Context(), nil); err != nil || calls != 2 {
		t.Fatal(err, calls)
	}
	future := time.Now().Add(runner.ModelCatalogRefreshTTLSec * time.Second)
	target := "second"
	if p.needsRefresh(nil, future) || !p.needsRefresh(&target, future) {
		t.Fatal("stale capability policy")
	}
}

func TestExpiry(t *testing.T) {
	target := "base"
	p := New(nil, &target)
	p.RecordUnsupportedTier(target, "fast")
	until := p.blocked[target]["fast"]
	if len(p.activeAt(until.Add(-time.Nanosecond))[target]) != 1 || len(p.activeAt(until)) != 0 || len(p.blocked) != 0 {
		t.Fatal("expiry boundary")
	}
	p.loadedAt = time.Now()
	if p.needsRefresh(nil, p.loadedAt) || !p.needsRefresh(nil, p.loadedAt.Add(runner.ModelCatalogRefreshTTLSec*time.Second)) {
		t.Fatal("ttl boundary")
	}
}

func TestFailuresDiscardPages(t *testing.T) {
	for _, tc := range []struct {
		name        string
		err         error
		cursor      any
		count       int
		unsupported bool
	}{
		{"method", &appserver.RPCRejected{Payload: map[string]any{"code": -32601}}, nil, 1, true},
		{"message", &appserver.RPCRejected{Payload: map[string]any{"message": "Unknown method"}}, nil, 1, true},
		{"denied", &appserver.RPCRejected{Payload: map[string]any{"message": "denied"}}, nil, 1, false},
		{"transport", errors.New("closed"), nil, 1, false},
		{"invalid", nil, nil, 1, false}, {"cycle", nil, "repeat", 2, false},
		{"cursor", nil, 1, 1, false}, {"limit", nil, "next", defaults.ModelCatalogMaxPages, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			calls := 0
			p := New(request(func(ctx context.Context, method string, params map[string]any) (map[string]any, error) {
				calls++
				if tc.cursor == nil {
					return map[string]any{"data": "bad"}, tc.err
				}
				page := sample("partial", "fast")
				page["nextCursor"] = tc.cursor
				if tc.name == "limit" {
					page["nextCursor"] = fmt.Sprint(calls)
				}
				return page, nil
			}), nil)
			if err := p.EnsureModelCatalog(t.Context(), nil); err != nil {
				t.Fatal(err)
			}
			tiers, def := p.Snapshot()
			if calls != tc.count || len(tiers) != 0 || def != nil || p.unsupported != tc.unsupported || p.needsRefresh(nil, time.Now().Add(time.Hour)) == tc.unsupported {
				t.Fatal(calls, tiers, def, p.unsupported)
			}
			p.CloseCatalogRefresh()
		})
	}
}

func TestCallerCancellationDoesNotStopRefresh(t *testing.T) {
	started, done := make(chan struct{}), make(chan struct{})
	p := New(request(func(ctx context.Context, method string, params map[string]any) (map[string]any, error) {
		close(started)
		<-ctx.Done()
		close(done)
		return nil, ctx.Err()
	}), nil)
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if err := p.EnsureModelCatalog(ctx, nil); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	<-started
	if err := p.EnsureModelCatalog(ctx, nil); !errors.Is(err, context.Canceled) {
		t.Fatal("did not join shared fetch", err)
	}
	select {
	case <-done:
		t.Fatal("caller cancelled pool fetch")
	default:
	}
	p.CloseCatalogRefresh()
	select {
	case <-done:
	default:
		t.Fatal("pool failed to join fetch")
	}
}
