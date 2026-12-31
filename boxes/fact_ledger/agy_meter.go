package fact_ledger

import (
	"errors"
	"fmt"
	"iter"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"bbx-go/contracts/ports/ledger"
)

var isoDate = regexp.MustCompile(`^[0-9]{4}(-[0-9]{2}-[0-9]{2}|[0-9]{4}|-W[0-9]{2}(-[1-7])?|W[0-9]{2}[1-7]?)`)
var isoClock = regexp.MustCompile(`^([0-9]{2}([0-9]{2}([0-9]{2})?|:[0-9]{2}(:[0-9]{2})?)?)([.,][0-9]+)?$`)

func validDate(date string) bool {
	compact := strings.ReplaceAll(date, "-", "")
	if strings.HasPrefix(compact, "0000") {
		return false
	}
	if !strings.Contains(compact, "W") {
		_, err := time.Parse("20060102", compact)
		return err == nil
	}
	year, _ := strconv.Atoi(compact[:4])
	week, _ := strconv.Atoi(compact[5:7])
	// December 28 always belongs to the final ISO week of the same year.
	_, last := time.Date(year, 12, 28, 0, 0, 0, 0, time.UTC).ISOWeek()
	return week >= 1 && week <= last
}

func validClock(clock string, offset bool) bool {
	m := isoClock.FindStringSubmatch(clock)
	if m == nil {
		return false
	}
	digits := strings.ReplaceAll(m[1], ":", "") + "0000"
	hour, _ := strconv.Atoi(digits[:2])
	minute, _ := strconv.Atoi(digits[2:4])
	second, _ := strconv.Atoi(digits[4:6])
	if offset {
		return hour*3600+minute*60+second < 24*3600
	}
	return hour < 24 && minute < 60 && second < 60
}

func plannerTime(value string) bool {
	date := isoDate.FindString(value)
	if date == "" || !validDate(date) {
		return false
	}
	tail := value[len(date):]
	if tail == "" {
		return true
	}
	// datetime.fromisoformat accepts a single Unicode separator.
	_, width := utf8.DecodeRuneInString(tail)
	clock := tail[width:]
	if i := strings.IndexAny(clock, "+-"); i >= 0 {
		return validClock(clock[:i], false) && validClock(clock[i+1:], true)
	}
	return validClock(strings.TrimSuffix(clock, "Z"), false)
}

func blank(value string) bool {
	return strings.TrimFunc(value, func(r rune) bool { return unicode.IsSpace(r) || r >= 0x1c && r <= 0x1f }) == ""
}

func usageCount(value any) any {
	if n, ok := value.(int); ok && n >= 0 {
		return n
	}
	return nil
}

func plannerEvent(row map[string]any, path, sessionID, workspace string) (ledger.FactEventInput, bool) {
	created, _ := row["created_at"].(string)
	step := usageCount(row["step_index"])
	if row["type"] != "PLANNER_RESPONSE" || step == nil || !plannerTime(created) {
		return ledger.FactEventInput{}, false
	}
	e := ledger.NewFactEventInput("other", "agy_response", 0)
	provider := "agy"
	key := fmt.Sprintf("agy:%s:%s:%d", sessionID, created, step)
	e.Provider = &provider
	e.ConversationID = sessionID
	e.Workspace = workspace
	e.TranscriptPath = path
	e.IdempotencyKey = &key
	e.Metrics = map[string]any{
		"created_at":           created,
		"input_tokens":         usageCount(row["input_tokens"]),
		"cached_input_tokens":  usageCount(row["cache_read_tokens"]),
		"output_tokens":        usageCount(row["output_tokens"]),
		"reasoning_tokens":     usageCount(row["reasoning_tokens"]),
		"response_duration_ms": usageCount(row["response_duration_ms"]),
	}
	return e, true
}

// IterAGYEvents reads planner usage in transcript order without changing the
// transcript or appending to the ledger. Corruption is counted on exhaustion.
func IterAGYEvents(path, sessionID, workspace string, onCorrupt func(int)) iter.Seq2[ledger.FactEventInput, error] {
	return func(yield func(ledger.FactEventInput, error) bool) {
		var zero ledger.FactEventInput
		if blank(sessionID) {
			yield(zero, errors.New("Expected a non-empty session ID"))
			return
		}
		parent, err := os.OpenRoot(filepath.Dir(path))
		if err != nil {
			yield(zero, err)
			return
		}
		defer parent.Close()
		stream, err := openRegular(parent, filepath.Base(path), os.O_RDONLY)
		if err != nil {
			yield(zero, err)
			return
		}
		defer stream.Close()
		readPlannerEvents(stream, filepath.Clean(path), sessionID, workspace, onCorrupt, yield)
	}
}

func readPlannerEvents(stream *os.File, path, sessionID, workspace string, onCorrupt func(int), yield func(ledger.FactEventInput, error) bool) {
	err := readRecords(stream, onCorrupt, func(row map[string]any, _ int64) bool {
		event, ok := plannerEvent(row, path, sessionID, workspace)
		return !ok || yield(event, nil)
	})
	if err != nil {
		yield(ledger.FactEventInput{}, err)
	}
}
