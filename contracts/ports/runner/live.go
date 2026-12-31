package runner

import (
	"encoding/json"
	"errors"
	"math"
	"regexp"
)

type Identifier = string
type Count = int
type Rate = float64
type Ratio = float64

const IdentifierPattern = "[A-Za-z0-9][A-Za-z0-9._-]{0,119}"

func liveID(value any) *Identifier {
	s, ok := value.(string)
	if ok {
		if valid, _ := regexp.MatchString("^"+IdentifierPattern+"$", s); valid {
			return &s
		}
	}
	return nil
}

func validCount(n int) bool { return n >= 0 && n < 1<<53 }

func liveCount(value any) *Count {
	if n, ok := value.(int); ok && validCount(n) {
		return &n
	}
	return nil
}

func validRate(n float64) bool { return n >= 0 && n <= math.MaxFloat64 }

func liveRate(value any) *Rate {
	var rate float64
	switch n := value.(type) {
	case int:
		rate = float64(n)
	case float64:
		rate = n
	case json.Number:
		f, err := n.Float64()
		if err != nil {
			return nil
		}
		rate = f
	default:
		return nil
	}
	if !validRate(rate) {
		return nil
	}
	return &rate
}

type LiveTurnPublic struct {
	SessionID      *Identifier `json:"session_id"`
	TurnID         *Identifier `json:"turn_id"`
	StepCount      *Count      `json:"step_count"`
	ElapsedSec     *Rate       `json:"elapsed_sec"`
	LastToolKind   *Identifier `json:"last_tool_kind"`
	Effort         *Identifier `json:"effort"`
	SubagentSpawns *Count      `json:"subagent_spawns"`
	TokPerSec      *Rate       `json:"tok_per_sec"`
}

// LiveTurnFromMapping projects only valid public scalars. Drop empty rows entirely.
func LiveTurnFromMapping(row map[string]any) *LiveTurnPublic {
	turn := LiveTurnPublic{
		SessionID: liveID(row["session_id"]), TurnID: liveID(row["turn_id"]),
		StepCount: liveCount(row["step_count"]), ElapsedSec: liveRate(row["elapsed_sec"]),
		LastToolKind: liveID(row["last_tool_kind"]), Effort: liveID(row["effort"]),
		SubagentSpawns: liveCount(row["subagent_spawns"]), TokPerSec: liveRate(row["tok_per_sec"]),
	}
	if turn == (LiveTurnPublic{}) {
		return nil
	}
	return &turn
}

// PoolLivePublic counts all active turns, including those without publishable fields.
type PoolLivePublic struct {
	Running         bool             `json:"running"`
	Stopping        bool             `json:"stopping"`
	ActiveTurns     int              `json:"active_turns"`
	LiveTurns       []LiveTurnPublic `json:"live_turns"`
	RecentTokPerSec *Rate            `json:"recent_tok_per_sec"`
	CacheHitRate    *Ratio           `json:"cache_hit_rate"`
}

func NewPoolLivePublic(p PoolLivePublic) (PoolLivePublic, error) {
	if !validCount(p.ActiveTurns) || (p.RecentTokPerSec != nil && !validRate(*p.RecentTokPerSec)) ||
		(p.CacheHitRate != nil && (!validRate(*p.CacheHitRate) || *p.CacheHitRate > 1)) {
		return PoolLivePublic{}, errors.New("Invalid public pool status")
	}
	if p.LiveTurns == nil {
		p.LiveTurns = []LiveTurnPublic{}
	}
	return p, nil
}

type PoolLiveSnapshot struct {
	Running         bool             `json:"running"`
	Stopping        bool             `json:"stopping"`
	PID             *int             `json:"pid"`
	SnapshotRoot    string           `json:"snapshot_root"`
	ActiveTurns     int              `json:"active_turns"`
	LiveTurns       []map[string]any `json:"live_turns"`
	RecentTokPerSec *float64         `json:"recent_tok_per_sec"`
	CacheHitRate    *float64         `json:"cache_hit_rate"`
	Reachable       bool             `json:"reachable"`
	Error           string           `json:"error"`
	PoolInstanceID  *string          `json:"pool_instance_id"`
}

func NewPoolLiveSnapshot(running bool) PoolLiveSnapshot {
	return PoolLiveSnapshot{Running: running, Reachable: true, LiveTurns: []map[string]any{}}
}

func (s PoolLiveSnapshot) ToPublic() (PoolLivePublic, error) {
	p := PoolLivePublic{Running: s.Running, Stopping: s.Stopping, ActiveTurns: s.ActiveTurns,
		RecentTokPerSec: s.RecentTokPerSec, CacheHitRate: s.CacheHitRate}
	for _, row := range s.LiveTurns {
		if turn := LiveTurnFromMapping(row); turn != nil {
			p.LiveTurns = append(p.LiveTurns, *turn)
		}
	}
	return NewPoolLivePublic(p)
}

type ProbeSnapshot struct {
	OK       bool              `json:"ok"`
	ProxyOK  bool              `json:"proxy_ok"`
	CodexBin string            `json:"codex_bin"`
	Pool     *PoolLiveSnapshot `json:"pool"`
	Detail   string            `json:"detail"`
}
