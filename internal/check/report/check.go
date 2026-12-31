// Package report verifies and summarizes the events from go test -json.
package report

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
)

type event struct {
	Action, Package, Test, Output string
	ImportPath, FailedBuild       string
	Elapsed                       float64
}

type run struct {
	name   string
	tests  map[string]event
	order  []string
	end    event
	cached bool
	log    strings.Builder
}

// Check accepts one complete, uncached run of the requested package.
func Check(path string, data []byte) error {
	runs, err := decode(data)
	if err != nil {
		return fmt.Errorf("%s: %w", path, err)
	}
	if len(runs) != 1 || runs[0].name != path {
		return fmt.Errorf("%s: 需要且只允许本包的测试事件", path)
	}
	r := runs[0]
	err = r.check()
	if err != nil && !r.cached && r.log.Len() != 0 {
		return fmt.Errorf("%w\n%s", err, strings.TrimRight(r.log.String(), "\n"))
	}
	return err
}

// A build failure can precede the test process's start and fail events.
// Keep reading to preserve the package name as well as the compiler output.
func decode(data []byte) ([]*run, error) {
	var runs []*run
	byName := make(map[string]*run)
	build := make(map[string][]string)
	var err error
	for line := range bytes.Lines(data) {
		var e event
		if problem := json.Unmarshal(line, &e); problem != nil {
			return runs, errors.Join(err, fmt.Errorf("go test JSON: %w", problem))
		}
		switch e.Action {
		case "build-output":
			build[e.ImportPath] = append(build[e.ImportPath], e.Output)
		case "build-fail":
			err = errors.Join(err, fmt.Errorf("构建失败 %s\n%s", e.ImportPath, strings.Join(build[e.ImportPath], "")))
		case "start":
			if e.Package == "" || e.Test != "" || byName[e.Package] != nil {
				return runs, errors.Join(err, fmt.Errorf("测试包 %q 启动事件无效或重复", e.Package))
			}
			r := &run{name: e.Package, tests: make(map[string]event)}
			byName[e.Package] = r
			runs = append(runs, r)
		default:
			r := byName[e.Package]
			if r == nil || r.end.Action != "" || e.Elapsed < 0 || !r.record(e) {
				return runs, errors.Join(err, fmt.Errorf("%s %s: 无效测试事件 %q", e.Package, e.Test, e.Action))
			}
		}
	}
	return runs, err
}

func (r *run) record(e event) bool {
	switch e.Action {
	case "output":
		r.log.WriteString(e.Output)
		r.cached = r.cached || isCached(e)
	case "run":
		if e.Test == "" || r.tests[e.Test].Action != "" {
			return false
		}
		r.order = append(r.order, e.Test)
		r.tests[e.Test] = e
	case "pause", "cont":
		return r.tests[e.Test].Action == "run"
	case "pass", "fail", "skip":
		if e.Test == "" {
			r.end = e
		} else if r.tests[e.Test].Action == "run" {
			r.tests[e.Test] = e
		} else {
			return false
		}
	default:
		return false
	}
	return true
}

func isCached(e event) bool {
	fields := strings.Fields(e.Output)
	return e.Test == "" && len(fields) >= 3 && fields[0] == "ok" &&
		fields[1] == e.Package && fields[2] == "(cached)"
}

func (r *run) check() error {
	switch {
	case r.cached:
		return fmt.Errorf("%s: 命中测试缓存，缺少实跑证据", r.name)
	case r.end.Action == "":
		return fmt.Errorf("%s: 包测试未结束", r.name)
	case r.end.FailedBuild != "":
		return fmt.Errorf("%s: 构建失败 %s", r.name, r.end.FailedBuild)
	case r.end.Action != "pass":
		return fmt.Errorf("%s: 包测试 %s", r.name, r.end.Action)
	case len(r.order) == 0:
		return fmt.Errorf("%s: 未执行用例", r.name)
	}
	for _, name := range r.order {
		if action := r.tests[name].Action; action != "pass" {
			return fmt.Errorf("%s %s: 用例未通过，最后事件 %s", r.name, name, action)
		}
	}
	return nil
}
