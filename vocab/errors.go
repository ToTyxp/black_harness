package vocab

// BbxError carries a domain failure. ExitCode controls the process, not the payload.
type BbxError struct {
	Phase, Code, Message string
	ExitCode             int
	Details              map[string]any
}

func NewError(phase, code, message string) *BbxError {
	if phase == "" {
		phase = "bbx"
	}
	if code == "" {
		code = "INTERNAL_ERROR"
	}
	if message == "" {
		message = code
	}
	return &BbxError{Phase: phase, Code: code, Message: message, ExitCode: 1, Details: make(map[string]any)}
}

func (e *BbxError) Error() string { return e.Message }

// Payload builds a fresh envelope. Details may only add fields.
func (e *BbxError) Payload() map[string]any {
	out := map[string]any{"ok": false, "phase": e.Phase, "code": e.Code, "error": e.Message}
	for key, value := range e.Details {
		if _, reserved := out[key]; !reserved {
			out[key] = value
		}
	}
	return out
}
