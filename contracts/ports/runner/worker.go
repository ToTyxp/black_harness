package runner

import (
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/primitives/batchedits"
)

func ValidateWorkerEffort(raw *string) (*string, error) {
	return modelpolicy.ValidateRoleEffort("worker", raw)
}

func ResolveWorkerEffort(explicit, specEffort *string) (string, error) {
	policy, err := modelpolicy.ResolveRoleTurnPolicy("worker", modelpolicy.Overrides{Effort: explicit, SpecEffort: specEffort})
	if err != nil {
		return "", err
	}
	return *policy.Effort, nil
}

func EscalateEffort(effective, maxEffort *string) (string, error) {
	return modelpolicy.EscalateRoleEffort("worker", effective, maxEffort)
}

// WorkerReceiptSchema returns a fresh tree so no turn can alter another turn's contract.
func WorkerReceiptSchema() map[string]any {
	return map[string]any{
		"type": "object", "additionalProperties": false,
		"required": []string{"state", "summary", "assumptions", "edits", "reads"},
		"properties": map[string]any{
			"state": map[string]any{
				"type":        "string",
				"enum":        []string{"completed", "need_context", "blocked", "failed"},
				"description": "Return edits for completed, reads for need_context, both empty for blocked or failed.",
			},
			"summary": map[string]any{
				"type":        "string",
				"description": "Summarize edits, missing context or blockers. The host runs verification.",
			},
			"edits": map[string]any{
				"type":        "array",
				"description": "Nonempty only for completed. Use null for unused fields.",
				"items":       batchedits.BatchEditItemSchema(true),
			},
			"reads": map[string]any{
				"type":        "array",
				"description": "Nonempty only for need_context. Request inclusive one-based lines from the base tree.",
				"items": map[string]any{
					"type": "object", "additionalProperties": false,
					"required": []string{"path", "start_line", "end_line"},
					"properties": map[string]any{
						"path":       map[string]any{"type": "string"},
						"start_line": map[string]any{"type": "integer", "minimum": 1},
						"end_line":   map[string]any{"type": "integer", "minimum": 1},
					},
				},
			},
			"assumptions": map[string]any{
				"type":        "array",
				"description": "Material assumptions made while implementing this slice; empty array if none.",
				"items":       map[string]any{"type": "string"},
			},
		},
	}
}
