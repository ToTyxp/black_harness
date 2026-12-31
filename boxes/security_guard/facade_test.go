package securityguard_test

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"

	securityguard "bbx-go/boxes/security_guard"
	"bbx-go/contracts/ports/guard"
)

func TestGuardFacadeContract(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	data, err := os.ReadFile("../../tests/fixtures/guard_facade.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Request      guard.HostToolRequest
			Auth         guard.SessionIdentity
			Host         guard.GuardVerdict
			CodexRequest guard.HostToolRequest `json:"codex_request"`
			Codex        guard.GuardVerdict
		}
	}
	if err = json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	port := securityguard.New()
	for _, tc := range fixture.Cases {
		id, err := port.Authenticate(tc.Request)
		if err != nil || !reflect.DeepEqual(id, tc.Auth) {
			t.Fatalf("identity %+v %v, want %+v", id, err, tc.Auth)
		}
		host, err := port.EvaluateHostTool(tc.Request, nil)
		if err != nil || !reflect.DeepEqual(host, tc.Host) {
			t.Fatalf("host %+v %v, want %+v", host, err, tc.Host)
		}
		codex, err := port.InspectCodexTool(tc.CodexRequest, false, nil)
		if err != nil || !reflect.DeepEqual(codex, tc.Codex) {
			t.Fatalf("codex %+v %v, want %+v", codex, err, tc.Codex)
		}
	}
}
