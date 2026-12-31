// Package jobhost transfers an already registered OCC batch to the job host
// from the submitting snapshot. It never infers launch authority from a lease.
package jobhost

import (
	"io"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"syscall"

	"bbx-go/contracts/cli/receipt"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

const (
	diagnosticLog = "job-host.stderr.log"
	rotateBytes   = 1 << 20
	diagWarning   = "JOB_HOST_DIAG_UNAVAILABLE"
	startFailure  = "JOB_HOST_START_FAILED"
	authorization = "GO\n"
)

type Runtime struct {
	OCC                             worktree.WorktreeOccPort
	ConfigDir, LogDir, SnapshotRoot string
	OpenWriter                      func(configDir, runtimeRoot string) (*os.File, error)
	Env                             map[string]string
}

// A missing log must not prevent handing off fresh WAL tickets. A nil
// *os.File maps to the null device when the child command is constructed.
func openDiagnostic(dir string) (*os.File, string) {
	if err := os.MkdirAll(dir, 0700); err != nil {
		return nil, diagWarning
	}
	log := filepath.Join(dir, diagnosticLog)
	if info, err := os.Lstat(log); err == nil && info.Size() >= rotateBytes {
		if err := os.Rename(log, log+".1"); err != nil {
			return nil, diagWarning
		}
	}
	file, err := os.OpenFile(log, os.O_WRONLY|os.O_CREATE|os.O_APPEND|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0600)
	if err != nil {
		return nil, diagWarning
	}
	if info, err := file.Stat(); err != nil || !info.Mode().IsRegular() {
		file.Close()
		return nil, diagWarning
	}
	return file, ""
}

func (rt Runtime) command(repo, wire string, lock, log *os.File) *exec.Cmd {
	entry := filepath.Join(rt.SnapshotRoot, "bin", "bbx-job-host")
	cmd := exec.Command(entry, "--", repo, wire)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	for _, key := range slices.Sorted(maps.Keys(rt.Env)) {
		if key != "BBX_CONFIG_DIR" && key != "BBX_LOG_DIR" {
			cmd.Env = append(cmd.Env, key+"="+rt.Env[key])
		}
	}
	cmd.Env = append(cmd.Env, "BBX_CONFIG_DIR="+rt.ConfigDir, "BBX_LOG_DIR="+rt.LogDir)
	if lock != nil {
		cmd.ExtraFiles = []*os.File{lock}
	}
	if log != nil {
		cmd.Stderr = log
	}
	return cmd
}

// The only successful transition writes GO after the PID handoff. Closing
// stdin without the frame tells the child it has no permission to run.
func start(cmd *exec.Cmd, handoff func(pid int) error) error {
	pipe, err := cmd.StdinPipe()
	if err != nil {
		return err
	}
	defer pipe.Close()
	if err := cmd.Start(); err != nil {
		return err
	}
	go cmd.Wait()
	if err := handoff(cmd.Process.Pid); err != nil {
		return err
	}
	_, err = io.WriteString(pipe, authorization)
	return err
}

func launchFailure(rt Runtime, repo string, result worktree.SubmitResult, cause error) error {
	failure := startFailure
	if err := rt.OCC.HandoffCamp(repo, result, nil, &failure); err != nil {
		return err
	}
	err := vocab.NewError("submit", startFailure, cause.Error())
	err.Details = map[string]any{"tickets": result.Tickets}
	return err
}

// LaunchJobs returns an optional diagnostic warning. The caller must not
// resubmit on a warning or abort tickets already stored by OCC.
func LaunchJobs(rt Runtime, repo string, result worktree.SubmitResult) (string, error) {
	compact, err := receipt.CompactSubmitResult(result)
	if err != nil {
		return "", err
	}
	if result.Replayed {
		return "", nil
	}
	lock, err := rt.OpenWriter(rt.ConfigDir, rt.SnapshotRoot)
	if err != nil {
		return "", err
	}
	if lock != nil {
		defer lock.Close()
	}
	log, warning := openDiagnostic(rt.LogDir)
	if log != nil {
		defer log.Close()
	}
	wire, err := jsonstrict.Marshal(compact)
	if err == nil {
		err = start(rt.command(repo, string(wire), lock, log), func(pid int) error {
			return rt.OCC.HandoffCamp(repo, result, &pid, nil)
		})
	}
	if err != nil {
		return "", launchFailure(rt, repo, result, err)
	}
	return warning, nil
}
