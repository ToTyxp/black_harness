package modelpolicy

import (
	"fmt"
	"slices"
	"strings"

	"bbx-go/contracts/primitives/schema"
)

type Overrides struct {
	Model, Effort, SpecEffort, ServiceTier *string
}

func GetWorkerContextPolicy() WorkerContextPolicy { return Default().WorkerContext }
func GetPoolPolicy() PoolConcurrencyPolicy        { return Default().Pool }
func GetMaxParallelVerifies() int                 { return Default().MaxParallelVerifies }

func AutoEscalateMaxEffort() string {
	levels := Default().Roles["worker"].AllowedEfforts
	return levels[len(levels)-1]
}

func (p ModelPolicy) role(name string) (RoleTurnPolicy, error) {
	role, ok := p.Roles[name]
	if !ok {
		return RoleTurnPolicy{}, fmt.Errorf("Unknown model policy role: '%s'", name)
	}
	return role, nil
}

func GetRolePolicy(role string) (RoleTurnPolicy, error) {
	return Default().role(role)
}

func validateEffort(role string, raw *string, levels []string) (*string, error) {
	if raw == nil {
		return nil, nil
	}
	v := strings.ToLower(strings.TrimSpace(*raw))
	if !slices.Contains(levels, v) {
		return nil, fmt.Errorf("Invalid %s reasoning effort: '%s'", role, *raw)
	}
	return &v, nil
}

func ValidateRoleEffort(role string, raw *string) (*string, error) {
	defaults, err := GetRolePolicy(role)
	if err != nil {
		return nil, err
	}
	return validateEffort(role, raw, defaults.AllowedEfforts)
}

func EscalateRoleEffort(role string, effective, maxEffort *string) (string, error) {
	resolved, err := ResolveRoleTurnPolicy(role, Overrides{Effort: effective})
	if err != nil {
		return "", err
	}
	if resolved.Effort == nil {
		return "", fmt.Errorf("Missing %s reasoning effort", role)
	}
	levels := resolved.AllowedEfforts
	limit, err := validateEffort(role, maxEffort, levels)
	if err != nil {
		return "", err
	}
	ceiling := len(levels) - 1
	if limit != nil {
		ceiling = slices.Index(levels, *limit)
	}
	current := slices.Index(levels, *resolved.Effort)
	if current > ceiling {
		return "", fmt.Errorf("%s effort exceeds max_effort: '%s'", role, levels[ceiling])
	}
	return levels[min(current+1, ceiling)], nil
}

func (p ModelPolicy) resolve(role string, opts Overrides) (RoleTurnPolicy, error) {
	turn, err := p.role(role)
	if err != nil {
		return RoleTurnPolicy{}, err
	}
	if opts.SpecEffort != nil && role != "worker" {
		return RoleTurnPolicy{}, fmt.Errorf("Only worker accepts spec_effort")
	}
	selected := opts.Effort
	if selected == nil {
		selected = opts.SpecEffort
	}
	if selected != nil {
		turn.Effort, err = validateEffort(role, selected, turn.AllowedEfforts)
		if err != nil {
			return RoleTurnPolicy{}, err
		}
	}
	if opts.ServiceTier != nil {
		tier := strings.ToLower(strings.TrimSpace(*opts.ServiceTier))
		if !slices.Contains(p.ServiceTiers, tier) {
			return RoleTurnPolicy{}, fmt.Errorf("Invalid service tier: '%s'", *opts.ServiceTier)
		}
		turn.ServiceTierPreference = []string{tier}
	}
	if opts.Model != nil {
		model, err := schema.NonEmptyStr(*opts.Model, "model")
		if err != nil {
			return RoleTurnPolicy{}, err
		}
		turn.Model = &model
	}
	return turn, nil
}

func ResolveRoleTurnPolicy(role string, opts Overrides) (RoleTurnPolicy, error) {
	return Default().resolve(role, opts)
}

func ResolveTurnTimeouts(role string, effort *string) (EffortTurnTimeout, error) {
	p := Default()
	turn, err := p.resolve(role, Overrides{Effort: effort})
	if err != nil {
		return EffortTurnTimeout{}, err
	}
	// Only exec can delegate effort selection to Codex.
	if turn.Effort == nil {
		return p.EffortTurnTimeouts["high"], nil
	}
	return p.EffortTurnTimeouts[*turn.Effort], nil
}
