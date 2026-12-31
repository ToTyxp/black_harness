package worktree_occ

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"strings"
	"testing"

	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

func leaseCode(t *testing.T, err error, code string) *vocab.BbxError {
	t.Helper()
	var domain *vocab.BbxError
	if !errors.As(err, &domain) || domain.Code != code {
		t.Fatalf("want %s, got %#v", code, err)
	}
	return domain
}

func leaseOK(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func TestOCCLeaseRules(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/occleaserules.json")
	leaseOK(t, err)
	var fixture struct {
		Cases []struct {
			Left, Right                    []string
			Digest, Witness, Message, Code string
		}
	}
	leaseOK(t, json.Unmarshal(data, &fixture))
	if len(fixture.Cases) != 6 {
		t.Fatal("incomplete scope fixture")
	}
	for _, c := range fixture.Cases {
		digest, err := Digest([]any{c.Left, c.Right, map[string]any{"key": "消息"}})
		if err != nil || digest != c.Digest {
			t.Errorf("digest %s, want %s (%v)", digest, c.Digest, err)
		}
		found, err := ScopeConflict(c.Left, c.Right)
		if c.Code != "" {
			e := leaseCode(t, err, c.Code)
			if e.Phase != "lease" || e.Message != c.Message {
				t.Errorf("got %+v want %q", e, c.Message)
			}
			continue
		}
		if err != nil || found != c.Witness {
			t.Fatalf("got %q, want %q (%v)", found, c.Witness, err)
		}
		other, err := CheckScope(c.Right, nil)
		leaseOK(t, err)
		scope, err := CheckScope(c.Left, []pathrules.Scope{other})
		if c.Witness == "" {
			if len(scope) == 0 || err != nil {
				t.Errorf("disjoint rejected %v", err)
			}
		} else if e := leaseCode(t, err, "SCOPE_CONFLICT"); e.Message != c.Witness || scope != nil {
			t.Errorf("expected witness %q, got %+v", c.Witness, e)
		}
	}
}

func TestOCCScopeLiteralBrackets(t *testing.T) {
	for other, want := range map[string]string{"src/a.go": "", "src/[ab].go": "src/[ab].go"} {
		got, err := ScopeConflict([]string{"src/[ab].go"}, []string{other})
		if err != nil || got != want {
			t.Errorf("literal brackets vs %q: %q, %v", other, got, err)
		}
	}
}

func TestOCCScopeErrors(t *testing.T) {
	if _, err := Digest(math.Inf(1)); err == nil {
		t.Fatal("non-finite digest")
	}
	_, err := CheckScope([]string{"../escape"}, nil)
	leaseCode(t, err, "INVALID_SCOPE")
	var patterns []string
	for i := range 12 {
		patterns = append(patterns, fmt.Sprintf("d/%d*%s", i, strings.Repeat("a", 200)))
	}
	compiled, err := CheckScope(patterns, nil)
	leaseOK(t, err)
	_, err = CheckScope(patterns, []pathrules.Scope{compiled})
	if e := leaseCode(t, err, "INVALID_SCOPE"); !strings.Contains(e.Message, "product") {
		t.Errorf("wrong product failure %v", e)
	}
}
