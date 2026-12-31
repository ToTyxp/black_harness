// Package cli translates parsed BBX commands into calls on the runtime ports.
package cli

import (
	"encoding/json"
	"fmt"

	"bbx-go/contracts/primitives/jsonstrict"
)

// AsDict projects a tagged port record into independent JSON values. Preserve
// integer precision and the distinction between nil and empty lists.
func AsDict(v any) (map[string]any, error) {
	data, err := json.Marshal(v)
	if err != nil {
		return nil, err
	}
	value, err := jsonstrict.Decode(data)
	if err != nil {
		return nil, err
	}
	obj, ok := value.(map[string]any)
	if !ok {
		return nil, fmt.Errorf("expected a JSON object, got %T", v)
	}
	return obj, nil
}
