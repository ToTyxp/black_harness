package runner

import (
	"crypto/sha256"
	"errors"
	"fmt"
	"strings"

	"bbx-go/contracts/primitives/runtimeenv"
)

// NextAttemptID numbers retries from the original opaque reservation ID.
func NextAttemptID(baseID string, startedCount int) (string, error) {
	if strings.TrimSpace(baseID) == "" || startedCount < 0 {
		return "", errors.New("Invalid attempt identity or count")
	}
	if startedCount == 0 {
		return baseID, nil
	}
	return fmt.Sprintf("%s:%d", baseID, uint64(startedCount)+1), nil
}

type AttemptIdentity struct {
	RequestID  string `json:"request_id"`
	AttemptID  string `json:"attempt_id"`
	LeaseID    string `json:"lease_id"`
	Generation int    `json:"generation"`
}

func (id AttemptIdentity) Validate() error {
	if id.Generation < 1 || strings.TrimSpace(id.RequestID) == "" || strings.TrimSpace(id.AttemptID) == "" || strings.TrimSpace(id.LeaseID) == "" {
		return errors.New("Invalid leased attempt identity")
	}
	return nil
}

func NewAttemptIdentity(requestID, attemptID, leaseID string, generation int) (AttemptIdentity, error) {
	id := AttemptIdentity{RequestID: requestID, AttemptID: attemptID, LeaseID: leaseID, Generation: generation}
	if err := id.Validate(); err != nil {
		return AttemptIdentity{}, err
	}
	return id, nil
}

type StopConfirmation struct {
	Confirmed      bool             `json:"confirmed"`
	Reason         string           `json:"reason"`
	PoolInstanceID *string          `json:"pool_instance_id"`
	ThreadID       *string          `json:"thread_id"`
	TurnID         *string          `json:"turn_id"`
	Unstarted      *AttemptIdentity `json:"unstarted"`
}

func (s StopConfirmation) ProvesUnstarted(identity AttemptIdentity) bool {
	return s.Confirmed && s.Reason == "not_started" && s.PoolInstanceID != nil && strings.TrimSpace(*s.PoolInstanceID) != "" &&
		s.ThreadID == nil && s.TurnID == nil && s.Unstarted != nil && *s.Unstarted == identity && identity.Validate() == nil
}

func RunnerAuthorityFor(configDir string) map[string]any {
	config := runtimeenv.ResolvePath(configDir)
	return map[string]any{"protocol": RunnerAuthorityProtocol, "config_dir_sha256": fmt.Sprintf("%x", sha256.Sum256([]byte(config)))}
}

type PoolBinding struct {
	PoolInstanceID string  `json:"pool_instance_id"`
	ThreadID       *string `json:"thread_id"`
	TurnID         *string `json:"turn_id"`
	LeaseID        string  `json:"lease_id"`
	Generation     int     `json:"generation"`
}

func NewPoolBinding(poolInstanceID string) PoolBinding {
	return PoolBinding{PoolInstanceID: poolInstanceID, Generation: 1}
}
