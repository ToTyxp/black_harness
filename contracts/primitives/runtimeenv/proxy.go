package runtimeenv

import (
	"fmt"
	"net/netip"
	"strconv"
	"strings"
	"unicode"

	"bbx-go/vocab"
)

const (
	defaultProxyHost = "127.0.0.1"
	defaultProxyPort = "18795"
)

func invalidProxy(message string) error {
	err := vocab.NewError("preflight", "invalid_proxy_config", message)
	err.ExitCode = vocab.TempFailureExitCode
	return err
}

// Match the original decimal parser: Unicode decimal digits occur in
// consecutive groups of ten, and a single underscore can separate digits.
func parsePort(raw string) (int, error) {
	s := strings.TrimSpace(raw)
	negative := strings.HasPrefix(s, "-")
	if negative || strings.HasPrefix(s, "+") {
		s = s[1:]
	}
	port := 0
	lastDigit := false
	for _, r := range s {
		if r == '_' && lastDigit {
			lastDigit = false
			continue
		}
		if !unicode.IsDigit(r) {
			lastDigit = false
			break
		}
		zero := r
		for unicode.IsDigit(zero - 1) {
			zero--
		}
		if port <= 65535 {
			port = 10*port + int((r-zero)%10)
		}
		lastDigit = true
	}
	if !lastDigit {
		return 0, invalidProxy("invalid literal for int() with base 10: " + literal(raw))
	}
	if negative || port == 0 || port > 65535 {
		return 0, invalidProxy("BBX_PROXY_PORT must be between 1 and 65535")
	}
	return port, nil
}

func literal(raw string) string {
	quoted := strconv.Quote(raw)
	escaped := strings.ReplaceAll(quoted[1:len(quoted)-1], "\\\"", "\"")
	if strings.Contains(raw, "'") && !strings.Contains(raw, "\"") {
		return quoted
	}
	return "'" + strings.ReplaceAll(escaped, "'", "\\'") + "'"
}

func ResolveLoopbackProxy(env map[string]string) (string, int, error) {
	host := strings.TrimSpace(value(env, "BBX_PROXY_HOST", defaultProxyHost))
	if strings.HasPrefix(host, "[") && strings.HasSuffix(host, "]") && strings.Contains(host, ":") {
		host = host[1 : len(host)-1]
	}
	addr, err := netip.ParseAddr(host)
	if err != nil {
		return "", 0, invalidProxy(fmt.Sprintf("%s does not appear to be an IPv4 or IPv6 address", literal(host)))
	}
	if !addr.IsLoopback() || addr.Zone() != "" {
		return "", 0, invalidProxy("BBX_PROXY_HOST must be a literal loopback IP address without a scope ID")
	}
	port, err := parsePort(value(env, "BBX_PROXY_PORT", defaultProxyPort))
	if err != nil {
		return "", 0, err
	}
	return addr.String(), port, nil
}
