package modeltiers

import (
	"encoding/json"
	"maps"
	"os"
	"slices"
	"testing"

	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/runner"
)

func text(v string) *string { return &v }

func TestModelTiersContract(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/modeltiers.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Supported, Preference, Want []string
			Explicit                    *string
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatal("fixture", err)
	}
	for _, tc := range fixture.Cases {
		tiers := Set{}
		for _, tier := range tc.Supported {
			tiers[tier] = struct{}{}
		}
		if got := ResolveServiceTierCandidates(tc.Explicit, text("m"), map[string]Set{"m": tiers}, nil, tc.Preference); !slices.Equal(got, tc.Want) {
			t.Errorf("%+v got %v", tc, got)
		}
	}
}

func TestModelTiersHandoff(t *testing.T) {
	role, err := modelpolicy.ResolveRoleTurnPolicy("worker", modelpolicy.Overrides{})
	if err != nil {
		t.Fatal(err)
	}
	turn := runner.TurnRequest{Role: "worker", Model: text("m")}
	if got := ResolveServiceTierCandidates(turn.ServiceTier, turn.Model, nil, nil, nil); !slices.Equal(got, role.ServiceTierPreference) || got[0] != PreferredTier() {
		t.Fatalf("policy preference %v", got)
	}
	catalog := map[string]Set{"m": ModelTiers(map[string]any{
		"defaultServiceTier": "standard", "additionalSpeedTiers": []any{"priority", " ULTRAFAST ", nil},
		"serviceTiers": []any{map[string]any{"id": "flex"}, false},
	})}
	if !maps.Equal(catalog["m"], Set{"standard": {}, "priority": {}, "ultrafast": {}, "flex": {}}) {
		t.Fatal(catalog)
	}
	blocked := map[string]Set{"m": {PreferredTier(): {}}}
	if got := ResolveServiceTierCandidates(turn.ServiceTier, turn.Model, catalog, blocked, role.ServiceTierPreference); !slices.Equal(got, []string{"fast"}) {
		t.Fatal(got)
	}
	if got := ResolveServiceTierCandidates(nil, nil, catalog, nil, []string{}); len(got) > 0 {
		t.Fatal(got)
	}
}

func TestNormalizationAndRejection(t *testing.T) {
	for _, v := range []any{nil, 1, " "} {
		if NormalizeServiceTier(v) != nil {
			t.Errorf("accepted %v", v)
		}
	}
	for input, want := range map[string]string{" Priority ": "fast", "standard": "default", "New": "unknown", "Flex": "flex"} {
		if got := NormalizeServiceTier(input); got == nil || *got != want {
			t.Errorf("%q got %v", input, got)
		}
	}
	if SupportsTier(Set{"fast": {}}, "default") {
		t.Fatal("unexpected capability")
	}
	for _, detail := range []string{"unknown tier: ultrafast", "Invalid serviceTier: ultrafast", "service_tier not supported", "service tier unavailable", "ultrafast is disabled"} {
		if !ShouldFallbackServiceTier(detail, text("ultrafast"), []string{"fast"}) {
			t.Errorf("missed %s", detail)
		}
	}
	for _, tc := range []struct {
		detail, tier string
		remaining    []string
	}{
		{"invalid default model", "default", []string{"flex"}}, {"service tier error", "fast", []string{"flex"}},
		{"context window exceeded", "ultrafast", []string{"fast"}}, {"service_tier fast unsupported", "fast", nil},
		{"non_tier unavailable", "fast", []string{"flex"}},
	} {
		if ShouldFallbackServiceTier(tc.detail, &tc.tier, tc.remaining) {
			t.Errorf("fallback for %s", tc.detail)
		}
	}
}

func TestDroppedTier(t *testing.T) {
	for _, tc := range []struct {
		reply     map[string]any
		requested *string
		want      bool
	}{
		{map[string]any{"serviceTier": nil}, text("fast"), true},
		{map[string]any{"serviceTier": "standard"}, text("fast"), true},
		{map[string]any{"serviceTier": "ultrafast"}, text("ultrafast"), false},
		{map[string]any{"serviceTier": nil}, text("default"), false},
		{map[string]any{}, text("ultrafast"), false},
	} {
		if got := WasServiceTierSilentlyDropped(tc.reply, tc.requested, []string{"flex"}); got != tc.want {
			t.Errorf("%+v got %v", tc, got)
		}
	}
}
