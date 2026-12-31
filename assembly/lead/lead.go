// Package lead binds the squad communication port to BBX's AGY relay.
package lead

import (
	"bbx-go/boxes/agy_relay"
	"bbx-go/contracts/ports/lead"
)

// New binds relay state to this workspace's configuration directory.
func New(configDir string) lead.LeadPort {
	return agyrelay.New(configDir)
}
