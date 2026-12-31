package reviewpolicy

// DefaultJSON is the exact release policy from review-policy.json at 34b70c13.
const DefaultJSON = `{
  "schema_version": 1,
  "repair_budget": {
    "window_rounds": 2,
    "branch_max_rounds": 8
  },
  "preflight": {
    "protect_violation": "block",
    "conflict_markers": "block",
    "whitespace_issues": "warn",
    "hotspot_advisory": {
      "max_file_lines": 500,
      "max_function_cc": 30,
      "max_items": 5
    },
    "gate_execution": {
      "idle_timeout_sec": 300,
      "wall_timeout_sec": 1200,
      "queue_timeout_sec": 1800,
      "max_host_slots": 1
    },
    "full_suite_gate_commands": ["make check"],
    "forbid_redundant_tests_when_full_suite": true
  },
  "modes": {
    "gate_only_skip": {
      "llm_required": false,
      "diff_scope": "none",
      "objective_binding": "frozen"
    },
    "incremental": {
      "llm_required": true,
      "diff_scope": "prior_to_head",
      "objective_binding": "prior_issues_and_delta"
    },
    "trunk_final": {
      "llm_required": true,
      "diff_scope": "full_plan_grouped_by_children",
      "objective_binding": "full_plan",
      "auto_multi_agent_min_files": 12,
      "auto_multi_agent_min_children": 2
    }
  },
  "report_schema": {
    "required_fields": [
      "verdict",
      "intent_aligned",
      "problem_summary",
      "issues",
      "assumptions",
      "open_items"
    ],
    "blocking_severities": ["P0", "P1"]
  }
}
`
