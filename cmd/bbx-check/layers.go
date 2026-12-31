package main

import (
	"bbx-go/internal/check/suite"
	"fmt"
	"io"
	"os"
)

type layerRun func(string, []string, string, io.Writer) error

var layers = map[string]layerRun{
	"race":        suite.Race,
	"system":      suite.System,
	"integration": suite.Integration,
}

func (w workspace) layer(name, root string, run layerRun) error {
	dir, err := os.MkdirTemp(w.home, name+"-")
	if err != nil {
		return err
	}
	fmt.Fprintln(w.out, name, dir)
	return run(root, w.env, dir, w.out)
}
