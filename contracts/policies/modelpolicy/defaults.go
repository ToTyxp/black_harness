package modelpolicy

// Only the timeout lookup uses this level when exec delegates effort selection.
const delegatedExecTimeoutEffort = "high"

// DefaultJSON is the exact release policy from model-policy.json at 34b70c13.
const DefaultJSON = `{
  "schema_version": 1,
  "reasoning_efforts": ["low", "medium", "high", "xhigh", "max"],
  "worker_max_effort": "high",
  "max_parallel_verifies": 2,
  "worker_context": {
    "max_inline_bytes": 65536,
    "max_initial_bytes": 196608,
    "max_reads_per_round": 8,
    "max_read_bytes_per_round": 65536,
    "max_total_read_bytes": 196608,
    "max_context_rounds": 4
  },
  "timeouts": {
    "turn_sec": 600.0, "model_catalog_sec": 10.0, "detach_sec": 5.0, "stalled_detach_sec": 30.0,
    "idle_sec": 180.0, "overtime_idle_sec": 60.0, "lead_wall_timeout_sec": 18000.0
  },
  "effort_turn_timeouts": {
    "low": {"soft_sec": 600.0, "max_sec": 1200.0},
    "medium": {"soft_sec": 600.0, "max_sec": 1200.0},
    "high": {"soft_sec": 600.0, "max_sec": 1200.0},
    "xhigh": {"soft_sec": 900.0, "max_sec": 1800.0},
    "max": {"soft_sec": 1200.0, "max_sec": 2400.0}
  },
  "pool": {
    "max_threads": 12,
    "max_depth": 1,
    "max_active_turns": 16,
    "max_active_worker_turns": 12,
    "soft_max_rss_mb": 4096
  },
  "service_tiers": ["ultrafast", "fast", "default", "flex"],
  "service_tier_preference": ["ultrafast", "fast"],
  "roles": {
    "worker": {"model": null, "effort": "medium"},
    "review": {"model": null, "effort": "high"},
    "exec": {"model": null, "effort": null},
    "plan_audit": {"model": "gpt-6.3-astra", "effort": "xhigh"}
  }
}
`
