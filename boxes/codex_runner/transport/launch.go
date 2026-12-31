package transport

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/boxes/codex_runner/diagnostics"
	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/textbudget"
)

const (
	daemonBinary  = "bbx-pool-daemon"
	startupBudget = 2048
)

func startupDiagnostics(path string, budget int) (string, error) {
	buffer, err := textbudget.NewHeadTailBytesBuffer(budget)
	if err != nil {
		return "", err
	}
	file, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer file.Close()
	reader := io.LimitReader(file, diagnostics.LogLimit)
	var chunk [readChunk]byte
	for {
		n, err := reader.Read(chunk[:])
		buffer.Feed(chunk[:n])
		if err == io.EOF {
			return buffer.Text(), nil
		}
		if err != nil {
			return "", err
		}
	}
}

func daemonPath(explicit, entry string) (string, error) {
	if explicit != "" {
		return explicit, nil
	}
	path, err := exec.LookPath(entry)
	if err != nil {
		return "", err
	}
	return filepath.Join(filepath.Dir(path), daemonBinary), nil
}

// Launch passes only the inherited lock, controlled environment and one
// bootstrap frame. Startup succeeds only after the new process reports its PID.
func (t UnixPoolTransport) Launch(config string, lock *os.File, identity protocol.Message, proxy map[string]string, deadline time.Time, deniedPaths []string, check runner.CancelCheck) error {
	if err := CheckCancelled(check); err != nil {
		return err
	}
	binary, err := daemonPath(t.Daemon, os.Args[0])
	if err != nil {
		return err
	}
	codex, ok := identity["codex"].(string)
	snapshot, hasSnapshot := identity["snapshot_root"].(string)
	if !ok || !hasSnapshot || lock == nil {
		return errors.New("Invalid pool launch identity")
	}
	bootstrap, err := protocol.Encode(protocol.Message{"proxy": proxy, "denied_paths": append([]string{}, deniedPaths...)})
	if err != nil {
		return err
	}
	path := filepath.Join(config, diagnostics.DaemonLog)
	log, err := diagnostics.OpenLog(path, nil)
	if err != nil {
		return err
	}
	cmd := exec.Command(binary, config, codex, snapshot, "3")
	cmd.Env = []string{"HOME=" + os.Getenv("HOME"), "TMPDIR=" + os.TempDir(), "PATH=" + os.Getenv("PATH")}
	// The daemon checks the same source profile as its caller. The private
	// app-server home is selected later, beyond this launch boundary.
	if source, ok := os.LookupEnv("CODEX_HOME"); ok {
		cmd.Env = append(cmd.Env, "CODEX_HOME="+source)
	}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	cmd.ExtraFiles = []*os.File{lock}
	cmd.Stderr = log
	cmd.Stdin = bytes.NewReader(bootstrap)
	err = cmd.Start()
	log.Close()
	if err != nil {
		return err
	}
	done := make(chan int, 1)
	go func() {
		cmd.Wait()
		done <- cmd.ProcessState.ExitCode()
		close(done)
	}()
	pid := cmd.Process.Pid
	err = t.awaitReady(config, path, pid, done, deadline, check)
	if err != nil {
		stopGroup(pid, done, defaults.ProcessShutdownTimeout)
	}
	return err
}

func (t UnixPoolTransport) awaitReady(config, path string, pid int, done <-chan int, deadline time.Time, check runner.CancelCheck) error {
	interval := defaults.ControlTimeout
	if check != nil {
		interval = defaults.CancelPoll
	}
	for time.Until(deadline) > 0 {
		if err := CheckCancelled(check); err != nil {
			return err
		}
		select {
		case code := <-done:
			detail, err := startupDiagnostics(path, startupBudget)
			if err != nil {
				return err
			}
			if strings.TrimSpace(detail) != "" {
				return errors.New(strings.TrimSpace(detail))
			}
			return fmt.Errorf("Codex pool startup exited with code %d", code)
		default:
		}
		status := Control(t, config, "status", min(interval, time.Until(deadline)))
		if status["pid"] == pid {
			detail, err := startupDiagnostics(path, startupBudget)
			if err != nil {
				return err
			}
			if detail != "" {
				dst := t.Stderr
				if dst == nil {
					dst = os.Stderr
				}
				_, err = io.WriteString(dst, detail)
			}
			return err
		}
		time.Sleep(min(defaults.PoolLockPoll, time.Until(deadline)))
	}
	detail, err := startupDiagnostics(path, startupBudget)
	if err != nil {
		return err
	}
	return poolTimeout(strings.TrimSpace("Codex pool startup timed out\n" + strings.TrimSpace(detail)))
}

// Descendants can survive the leader. Always signal the session's group
// after the bounded grace period, even when the leader has already exited.
func stopGroup(pid int, done <-chan int, grace time.Duration) {
	syscall.Kill(-pid, syscall.SIGTERM)
	select {
	case <-done:
	case <-time.After(grace):
	}
	syscall.Kill(-pid, syscall.SIGKILL)
	select {
	case <-done:
	case <-time.After(grace):
	}
}
