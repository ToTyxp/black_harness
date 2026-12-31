// Package modeltiers selects service tiers without starting a turn.
package modeltiers

import (
	"regexp"
	"slices"
	"strings"

	"bbx-go/contracts/policies/modelpolicy"
)

type Set = map[string]struct{}

// ServiceTierPreference leaves an explicit list intact, including an empty
// list produced by catalog filtering. Only nil requests the worker defaults.
func ServiceTierPreference(preferred []string) []string {
	if preferred != nil {
		return preferred
	}
	return modelpolicy.Default().Roles["worker"].ServiceTierPreference
}

func PreferredTier() string { return ServiceTierPreference(nil)[0] }

func clean(value any) string {
	s, _ := value.(string)
	return strings.ToLower(strings.TrimSpace(s))
}

func NormalizeServiceTier(value any) *string {
	tier := clean(value)
	switch tier {
	case "":
		return nil
	case "priority":
		tier = "fast"
	case "standard":
		tier = "default"
	}
	if !slices.Contains(modelpolicy.Default().ServiceTiers, tier) {
		tier = "unknown"
	}
	return &tier
}

func SupportsTier(supported Set, tier string) bool {
	for value := range supported {
		if normalized := NormalizeServiceTier(value); normalized != nil && *normalized == tier {
			return true
		}
	}
	return false
}

// A nil preference selects policy defaults. An explicit tier stays pinned,
// including when the catalog does not advertise it.
func ResolveServiceTierCandidates(explicitTier, model *string, modelTiers, unsupported map[string]Set, preferred []string) []string {
	if explicitTier != nil {
		return []string{*explicitTier}
	}
	var key string
	var supported Set
	if model != nil && *model != "" {
		key = *model
		supported = modelTiers[key]
	}
	result := []string{}
	for _, tier := range ServiceTierPreference(preferred) {
		if _, blocked := unsupported[key][tier]; !blocked && (supported == nil || SupportsTier(supported, tier)) {
			result = append(result, tier)
		}
	}
	return result
}

var tierName = regexp.MustCompile(`(^|[^\pL\pN_])(service_?tier|tier)($|[^\pL\pN_])`)

func ShouldFallbackServiceTier(detail string, current *string, remaining []string) bool {
	if current == nil || *current == "" || len(remaining) == 0 {
		return false
	}
	lower := strings.ToLower(detail)
	if !tierName.MatchString(lower) && (*current == "default" || !slices.Contains(strings.Fields(lower), *current)) {
		return false
	}
	for _, hint := range []string{"unsupported", "invalid", "unavailable", "not available", "not supported", "unknown",
		"denied", "disallowed", "disabled", "not enabled", "not allowed", "does not support"} {
		if strings.Contains(lower, hint) {
			return true
		}
	}
	return false
}

func WasServiceTierSilentlyDropped(response map[string]any, requested *string, remaining []string) bool {
	raw, present := response["serviceTier"]
	if requested == nil || *requested == "default" || len(remaining) == 0 || !present {
		return false
	}
	selected := NormalizeServiceTier(raw)
	return selected == nil || *selected == "default"
}

// ModelTiers preserves wire spellings. Alias normalization occurs at lookup.
func ModelTiers(entry map[string]any) Set {
	values := []any{entry["defaultServiceTier"]}
	if speed, ok := entry["additionalSpeedTiers"].([]any); ok {
		values = append(values, speed...)
	}
	tiers, _ := entry["serviceTiers"].([]any)
	for _, tier := range tiers {
		if item, ok := tier.(map[string]any); ok {
			values = append(values, item["id"])
		}
	}
	result := Set{}
	for _, value := range values {
		if name := clean(value); name != "" {
			result[name] = struct{}{}
		}
	}
	return result
}
