package main

import (
	"bytes"
	"errors"
	"fmt"
	"os"

	"bbx-go/internal/check/inventory"
	"bbx-go/internal/check/report"
	"bbx-go/internal/check/unit"
)

func (w workspace) units(filter string) error {
	packages, err := inventory.List(w.root, w.env)
	if err != nil {
		return err
	}
	if filter != "" {
		for _, p := range packages {
			if p.Path == filter {
				return w.measure(w.root, []inventory.Package{p})
			}
		}
		return fmt.Errorf("unit: 未找到包 %q", filter)
	}
	return w.measure(w.root, packages)
}

func (w workspace) measure(dir string, packages []inventory.Package) error {
	evidence, err := os.MkdirTemp(w.home, "unit-")
	if err != nil {
		return err
	}
	fmt.Fprintln(w.out, "unit", evidence)
	var events bytes.Buffer
	run := unit.Run
	if w.task != nil {
		run = w.task.budget.Run
	}
	err = run(dir, w.env, evidence, packages, &events)
	if events.Len() > 0 {
		err = errors.Join(err, report.Summary(events.Bytes(), w.out))
	}
	if err != nil {
		return fmt.Errorf("unit: %w", err)
	}
	return nil
}
