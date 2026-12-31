package guardpolicy

import "slices"

// ReleaseBinary replaces the publish script in a Go release. The original
// names stay in the pinned policy for hosts with existing script commands.
const ReleaseBinary = "bbx-release"

func (p HostConfirmationPolicy) ReleaseProgram(name string) bool {
	return name == ReleaseBinary || slices.Contains(p.ReleaseScripts, name)
}
