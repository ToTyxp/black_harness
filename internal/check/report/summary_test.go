package report

import (
	"errors"
	"io"
	"strings"
	"testing"
)

const noFiles = start + `{"Action":"output","Package":"p","Output":"?   \tp\t[no test files]\n"}
{"Action":"skip","Package":"p"}
`

func TestSummaryByPackage(t *testing.T) {
	other := strings.ReplaceAll(ok, `"p"`, `"q"`)
	slow := strings.ReplaceAll(testRun+testPass, "TestX", "TestY")
	data := start + testRun + other + testPass + strings.Replace(slow, "0.24", "0.26", 1) + end
	var out strings.Builder
	if err := Summary([]byte(data), &out); err != nil {
		t.Fatal(err)
	}
	want := "p 0.270s 最慢 TestY 0.260s\nq 0.270s 最慢 TestX 0.240s\n"
	if out.String() != want {
		t.Fatalf("summary = %q, want %q", out.String(), want)
	}
}

func TestSummaryReproduction(t *testing.T) {
	t.Run("o'k.[1]+", checkReproduction)
}

func checkReproduction(t *testing.T) {
	log := `{"Package":"p","Action":"output","Test":"TestX","Output":"x_test.go:9: want 3, got 8\n"}
`
	failure := start + testRun + log + strings.ReplaceAll(testPass+end, "pass", "fail")
	failure = strings.ReplaceAll(failure, "TestX", t.Name())
	data := strings.ReplaceAll(failure+ok, `"p"`, `"bbx-go/internal/check/report"`)
	var out strings.Builder
	if err := Summary([]byte(data), &out); err == nil {
		t.Fatal("accepted rerun after failure")
	}
	for _, evidence := range []string{
		"x_test.go:9: want 3, got 8",
		t.Name() + " fail 0.240s",
		`CGO_ENABLED=0 go test -count=1 -run '^TestSummaryReproduction$/^o'\''k\.\[1\]\+$' 'bbx-go/internal/check/report'`,
		"重复",
	} {
		if !strings.Contains(out.String(), evidence) {
			t.Errorf("missing %q in %q", evidence, out.String())
		}
	}
}

func TestSummaryRejectedEvidence(t *testing.T) {
	for _, tc := range []struct{ data, want string }{
		{"", "未收到"},
		{"{", "JSON"},
		{start + testRun + testPass, "包测试未结束"},
		{start + testRun, "TestX run"},
		{start + testRun + strings.Replace(testPass, "pass", "skip", 1) + end, "TestX skip"},
		{noFiles, "包测试 skip"},
		{buildFailed, "p.go:6:1: undefined: x"},
		{buildFailed, "go test -count=1 'p'"},
		{cached, "缓存"},
	} {
		var out strings.Builder
		if err := Summary([]byte(tc.data), &out); err == nil || !strings.Contains(out.String(), tc.want) {
			t.Errorf("Summary(%q) = %q, %v, want error with %q", tc.data, out.String(), err, tc.want)
		}
		if tc.data == cached && strings.Contains(out.String(), "0.2") {
			t.Errorf("replayed cached elapsed times in %q", out.String())
		}
	}
}

func TestRaceSummary(t *testing.T) {
	other := strings.ReplaceAll(ok, `"p"`, `"q"`)
	var out strings.Builder
	if err := RaceSummary([]byte(noFiles+other), &out); err != nil || !strings.Contains(out.String(), "p N/A") {
		t.Fatalf("race summary = %q, %v", out.String(), err)
	}
	if err := RaceSummary([]byte(noFiles), io.Discard); err == nil {
		t.Fatal("accepted all N/A")
	}
	out.Reset()
	if err := RaceSummary([]byte(strings.ReplaceAll(ok, "pass", "fail")), &out); err == nil ||
		!strings.Contains(out.String(), "CGO_ENABLED=1 go test -count=1 -race -run '^TestX$' 'p'") {
		t.Fatalf("missing race reproducer in %q, %v", out.String(), err)
	}
}

type brokenWriter struct{}

func (brokenWriter) Write([]byte) (int, error) { return 0, io.ErrClosedPipe }

func TestSummaryWriteFailure(t *testing.T) {
	err := Summary([]byte(ok), brokenWriter{})
	if !errors.Is(err, io.ErrClosedPipe) {
		t.Fatalf("writer error = %v", err)
	}
}
