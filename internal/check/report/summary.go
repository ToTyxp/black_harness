package report

import (
	"errors"
	"fmt"
	"io"
	"regexp"
	"strings"
)

// Summary reports each tested package, including interleaved runs.
func Summary(data []byte, w io.Writer) error {
	return summarize(data, w, false)
}

// RaceSummary uses the race detector for reproductions. Packages without
// test files are reported separately and cannot satisfy the run on their own.
func RaceSummary(data []byte, w io.Writer) error {
	return summarize(data, w, true)
}

func summarize(data []byte, w io.Writer, race bool) error {
	var out strings.Builder
	runs, err := decode(data)
	if err != nil {
		fmt.Fprintln(&out, err)
	}
	tested := false
	for _, r := range runs {
		if race && r.noTestFiles() {
			fmt.Fprintf(&out, "%s N/A 无测试文件\n", r.name)
			continue
		}
		tested = true
		err = errors.Join(err, r.describe(&out, race))
	}
	if !tested && err == nil {
		err = errors.New("未收到可验收的测试包")
		fmt.Fprintln(&out, err)
	}
	_, writeErr := io.WriteString(w, out.String())
	return errors.Join(err, writeErr)
}

func (r *run) noTestFiles() bool {
	return r.end.Action == "skip" && len(r.order) == 0 &&
		strings.Join(strings.Fields(r.log.String()), " ") == "? "+r.name+" [no test files]"
}

func (r *run) slowest() event {
	var slow event
	for _, name := range r.order {
		e := r.tests[name]
		if (e.Action == "pass" || e.Action == "fail") && (slow.Test == "" || e.Elapsed > slow.Elapsed) {
			slow = e
		}
	}
	return slow
}

func (r *run) describe(out *strings.Builder, race bool) error {
	err := r.check()
	if r.cached {
		fmt.Fprintln(out, err)
		rerun(out, race, r.name, "")
		return err
	}
	if slow := r.slowest(); slow.Test != "" {
		out.WriteString(r.name)
		if r.end.Action == "pass" || r.end.Action == "fail" {
			fmt.Fprintf(out, " %.3fs", r.end.Elapsed)
		}
		fmt.Fprintf(out, " 最慢 %s %.3fs\n", slow.Test, slow.Elapsed)
	}
	if err == nil {
		return nil
	}
	fmt.Fprintln(out, err)
	if r.log.Len() != 0 {
		fmt.Fprintln(out, strings.TrimRight(r.log.String(), "\n"))
	}
	targeted := false
	for _, name := range r.order {
		e := r.tests[name]
		if e.Action != "pass" {
			fmt.Fprintf(out, "%s %s", name, e.Action)
			if e.Action == "fail" {
				fmt.Fprintf(out, " %.3fs", e.Elapsed)
			}
			out.WriteByte('\n')
			rerun(out, race, r.name, name)
			targeted = true
		}
	}
	if !targeted {
		rerun(out, race, r.name, "")
	}
	return err
}

// Go splits -run at each slash. Anchor and escape the components separately
// before quoting the argument for the shell.
func rerun(out *strings.Builder, race bool, pkg, test string) {
	command := "CGO_ENABLED=0 go test -count=1"
	if race {
		command = "CGO_ENABLED=1 go test -count=1 -race"
	}
	if test != "" {
		parts := strings.Split(test, "/")
		for i, part := range parts {
			parts[i] = "^" + regexp.QuoteMeta(part) + "$"
		}
		command += " -run " + quote(strings.Join(parts, "/"))
	}
	fmt.Fprintln(out, command, quote(pkg))
}

func quote(s string) string {
	return "'" + strings.ReplaceAll(s, "'", `'\''`) + "'"
}
