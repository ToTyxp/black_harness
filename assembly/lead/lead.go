// Package lead binds the squad communication port to BBX's AGY relay.
package lead

import (
	"bbx-go/boxes/agy_relay"
	"bbx-go/contracts/ports/lead"
)

// New binds relay state to this workspace's configuration directory.
func New(configDir string) lead.LeadPort {
	return NewWithDone(configDir, nil)
}

// NewWithDone passes only the invocation's cancellation signal to the relay.
func NewWithDone(configDir string, done <-chan struct{}) lead.LeadPort {
	return agyrelay.NewWithDone(configDir, done)
}
