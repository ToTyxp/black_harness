package main

import (
	"bbx-go/internal/check/inventory"
	"bbx-go/internal/check/unit"
	"fmt"
	"os"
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
	if err := unit.Run(dir, w.env, evidence, packages, w.out); err != nil {
		return fmt.Errorf("unit: %w", err)
	}
	return nil
}
