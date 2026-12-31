package main

import (
	"errors"
	"fmt"
	"io"
	"os"
	"strings"

	"bbx-go/internal/check/suite"
)

type layerRun func(string, []string, string, io.Writer) error

var layers = map[string]layerRun{
	"race":        suite.Race,
	"system":      suite.System,
	"integration": suite.Integration,
}

func needsScenarioRoot(name string) bool {
	return name == "system" || name == "race"
}

func (w workspace) layer(name, candidateRoot string, run layerRun) (err error) {
	dir, err := os.MkdirTemp(w.home, name+"-")
	if err != nil {
		return err
	}
	fmt.Fprintln(w.out, name, dir)
	if !needsScenarioRoot(name) {
		return run(candidateRoot, w.env, dir, w.out)
	}

	// A candidate can be materialized inside .git. Business scenarios must
	// live under the real checkout so the host path guard can admit them.
	tmp, err := os.MkdirTemp(w.root, "scenario-")
	if err != nil {
		return err
	}
	defer func() { err = errors.Join(err, os.RemoveAll(tmp)) }()
	env := make([]string, 0, len(w.env)+1)
	for _, entry := range w.env {
		if !strings.HasPrefix(entry, "TMPDIR=") {
			env = append(env, entry)
		}
	}
	return run(candidateRoot, append(env, "TMPDIR="+tmp), dir, w.out)
}
