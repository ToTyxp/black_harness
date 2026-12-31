package receipt_test

import (
	"errors"
	"testing"

	"bbx-go/contracts/cli/receipt"
	"bbx-go/vocab"
)

func TestCompactIdentitySeparators(t *testing.T) {
	for _, sep := range []string{"\x1c", "\x1d", "\x1e", "\x1f"} {
		for _, key := range []string{"request_id", "run_id", "branch", "instance_id", "lease_id", "slice_id", "attempt_id"} {
			payload := ipcObject(t, []byte(`{"request_id":"q","run_id":"r","replayed":false,"ticket_defaults":{"branch":"b","instance_id":"i"},"tickets":[{"lease_id":"l","slice_id":"s","attempt_id":"a","state":"ACTIVE","generation":1,"binding":{}}]}`))
			row := payload["tickets"].([]any)[0].(map[string]any)
			switch key {
			case "request_id", "run_id":
				payload[key] = sep
			case "branch", "instance_id":
				payload["ticket_defaults"].(map[string]any)[key] = sep
			default:
				row[key] = sep
			}
			_, err := receipt.RestoreSubmitResult(payload)
			var issue *vocab.BbxError
			if !errors.As(err, &issue) || issue.Code != "INVALID_JOB_RECEIPT" || issue.Phase != "submit" {
				t.Fatalf("blank %s %q: %v", key, sep, err)
			}
		}
	}
}
