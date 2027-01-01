// bbx-check is run at the root of an independent BBX-GO checkout.
package main

import (
	"fmt"
	"io"
	"os"
	"path/filepath"
	"time"

	"bbx-go/internal/check/architecture"
	"bbx-go/internal/check/catalog"
	"bbx-go/internal/check/deps"
	"bbx-go/internal/check/source"
)

const policyFile = "check-policy.json"

type workspace struct {
	root string
	home string
	env  []string
	out  io.Writer
	task *replayTask
}

func main() { launch(os.Args, os.Exit) }

func launch(args []string, exit func(int)) {
	root, err := os.Getwd()
	if err == nil {
		err = run(root, args, os.Stdout)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "bbx-check:", err)
		exit(1)
	}
}

// Keep tool downloads, telemetry, test sandboxes and reports inside the repository.
func open(root string, out io.Writer) (workspace, error) {
	home := filepath.Join(root, ".git", "bbx")
	tmp := filepath.Join(home, "tmp")
	git := filepath.Dir(home)
	for _, dir := range []string{git, home, tmp, filepath.Join(home, "home"), filepath.Join(home, "cache"), filepath.Join(home, "mod")} {
		info, err := os.Lstat(dir)
		if os.IsNotExist(err) && dir != git {
			err = os.Mkdir(dir, 0700)
			if err == nil {
				continue
			}
		}
		if err != nil || !info.IsDir() {
			return workspace{}, fmt.Errorf("需要仓内独立目录 %s (%v)", dir, err)
		}
	}
	return workspace{root: root, home: home, out: out, env: []string{
		"PATH=" + os.Getenv("PATH"), "HOME=" + filepath.Join(home, "home"), "TMPDIR=" + tmp,
		"GOCACHE=" + filepath.Join(home, "cache"), "GOMODCACHE=" + filepath.Join(home, "mod"),
		"GOPATH=" + filepath.Join(home, "home", "go"),
		"GOPROXY=off", "GOTOOLCHAIN=local", "GOENV=off", "GOWORK=off", "CGO_ENABLED=0",
		"GOFLAGS=-mod=readonly -buildvcs=false",
	}}, nil
}

func run(root string, args []string, out io.Writer) error {
	w, err := open(root, out)
	if err != nil {
		return err
	}
	return w.dispatch(args)
}

func (w workspace) command(args []string) error {
	if len(args) == 2 && args[0] == "commit" {
		return w.replay(args[1])
	}
	if len(args) == 2 && args[0] == "merge" {
		return w.merge(args[1])
	}
	if len(args) == 2 && args[0] == "unit" {
		return w.units(args[1])
	}
	if len(args) == 1 {
		if run, ok := layers[args[0]]; ok {
			return w.layer(args[0], w.root, run)
		}
		switch args[0] {
		case "fast":
			return w.inspect(w.root, catalog.Check)
		case "release-check":
			fmt.Fprintln(w.out, "release-check 仅核对静态规则和发布入口，运行结果与外部证据另验")
			return w.inspect(w.root, catalog.CheckRelease)
		case "unit":
			return w.units("")
		case "commit":
			return w.commit("")
		case "install":
			return w.install(os.Executable())
		case "merge":
			return w.merge("")
		}
	}
	return fmt.Errorf("用法 bbx-check fast | release-check | unit [包导入路径] | commit [提交] | install | integration | system | race | merge [已验收目标]")
}

func (w workspace) inspect(dir string, checkCatalog func(string) error) error {
	policy, err := os.ReadFile(filepath.Join(dir, policyFile))
	if err != nil {
		return err
	}
	return w.static(dir, policy, checkCatalog)
}

func (w workspace) static(dir string, policy []byte, checkCatalog func(string) error) error {
	start := time.Now()
	checks := []struct {
		name  string
		check func() error
	}{
		{"source", func() error { return source.Check(dir, policy) }},
		{"deps", func() error { return deps.Check(dir, policy, w.env) }},
		{"architecture", func() error { return architecture.Check(dir) }},
		{"catalog", func() error { return checkCatalog(dir) }},
	}
	for _, rule := range checks {
		if rule.name == "catalog" && checkCatalog == nil {
			continue
		}
		if err := rule.check(); err != nil {
			return fmt.Errorf("%s: %w", rule.name, err)
		}
	}
	fmt.Fprintf(w.out, "fast OK %s\n", time.Since(start).Round(time.Millisecond))
	return nil
}
