package runtimehook

import (
	"regexp"
	"strconv"
	"strings"
	"unicode"

	"bbx-go/contracts/primitives/jsonstrict"
)

var (
	commandOutput = regexp.MustCompile("(?m)^Command output:\\r?\\n")
	processCode   = regexp.MustCompile(`(?m)^Command exited with code (-?\p{Nd}+)\.`)
)

func hookSpace(c rune) bool {
	return unicode.IsSpace(c) || c >= 0x1c && c <= 0x1f
}

func strip(value string) string {
	return strings.TrimFunc(value, hookSpace)
}

func asciiDigit(c rune) rune {
	if c <= unicode.MaxASCII {
		return c
	}
	first := c
	for unicode.IsDigit(first - 1) {
		first--
	}
	return '0' + (c-first)%10
}

// UnwrapHostCommandOutput returns the command body and optional process exit.
// An explicit zero is distinct from a missing wrapper.
func UnwrapHostCommandOutput(raw any) (string, *int) {
	body, _ := raw.(string)
	var exit *int
	if match := processCode.FindStringSubmatch(body); match != nil {
		code, _ := strconv.Atoi(strings.Map(asciiDigit, match[1]))
		exit = &code
	}
	if marker := commandOutput.FindStringIndex(body); marker != nil {
		body = body[marker[1]:]
	}
	return strip(body), exit
}

// DecodeBBXResultJSON accepts a complete object or the last line after progress.
// A malformed final line never reuses an earlier progress object as evidence.
func DecodeBBXResultJSON(raw any) (map[string]any, *int) {
	body, exit := UnwrapHostCommandOutput(raw)
	if body == "" {
		return nil, exit
	}
	result, _ := jsonstrict.Decode([]byte(body))
	obj, _ := result.(map[string]any)
	if i := strings.LastIndexByte(body, '\n'); obj == nil && i >= 0 {
		result, _ = jsonstrict.Decode([]byte(body[i+1:]))
		obj, _ = result.(map[string]any)
	}
	return obj, exit
}
