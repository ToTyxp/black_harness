package reviewengine

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"bbx-go/contracts/policies/reviewpolicy"
	"bbx-go/vocab"
)

func samples[T any](t *testing.T, id string) []T {
	t.Helper()
	data, err := os.ReadFile("../../tests/fixtures/" + id + ".json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Baseline string
		Cases    []T
	}
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(fixture.Cases) == 0 {
		t.Fatal("missing Python review samples")
	}
	return fixture.Cases
}

func requireDomain(t *testing.T, err error, code string, exit int) *vocab.BbxError {
	t.Helper()
	var e *vocab.BbxError
	if !errors.As(err, &e) || e.Phase != "review" || e.Code != code || e.ExitCode != exit {
		t.Fatalf("want review/%s exit %d, got %+v", code, exit, err)
	}
	return e
}

func TestReviewReport(t *testing.T) {
	type sample struct {
		Input, Error string
		Result       map[string]any
	}
	schema := reviewpolicy.GetReviewPolicy().ReportSchema
	path := filepath.Join(t.TempDir(), "report.json")
	for _, name := range []string{"", path} {
		if ArchivedReport(name, schema) != nil {
			t.Fatal("missing archive supplied evidence")
		}
	}
	for _, tc := range samples[sample](t, "review_report") {
		report, err := ParseReport(tc.Input, schema)
		if tc.Error != "" {
			e := requireDomain(t, err, "INVALID_REVIEW_REPORT", 1)
			if e.Error() != tc.Error {
				t.Errorf("%s: got %q want %q", tc.Input, e.Error(), tc.Error)
			}
		} else if err != nil || !reflect.DeepEqual(report, tc.Result) {
			t.Errorf("report: %+v %v", report, err)
		}
		if err := os.WriteFile(path, []byte(tc.Input), 0600); err != nil {
			t.Fatal(err)
		}
		if value := ArchivedReport(path, schema); !reflect.DeepEqual(value, tc.Result) {
			t.Errorf("reused wrong archive: %v", value)
		}
	}
}

func TestUnexpectedReportFields(t *testing.T) {
	schema := reviewpolicy.GetReviewPolicy().ReportSchema
	for _, text := range []string{`{}`, `{"verdict":"PASS","intent_aligned":true,"problem_summary":"done","issues":[],"assumptions":[],"open_items":[],"extra":true}`} {
		_, err := ParseReport(text, schema)
		requireDomain(t, err, "INVALID_REVIEW_REPORT", 1)
	}
}

func TestReviewBlankReportText(t *testing.T) {
	schema := reviewpolicy.GetReviewPolicy().ReportSchema
	for _, text := range []string{"\x1c", "\x1d", "\x1e", "\x1f"} {
		raw, err := json.Marshal(map[string]any{"verdict": "PASS", "intent_aligned": true, "problem_summary": "\t" + text + "\u3000", "open_items": []string{}, "issues": []string{}, "assumptions": []string{}})
		if err != nil {
			t.Fatal(err)
		}
		_, err = ParseReport(string(raw), schema)
		if issue := requireDomain(t, err, "INVALID_REVIEW_REPORT", 1); issue.Error() != "Expected a nonblank problem_summary" {
			t.Fatal(issue)
		}
		if strip(text+"ok"+" "+text) != "ok" {
			t.Fatal("lost nonempty review text")
		}
	}
}
