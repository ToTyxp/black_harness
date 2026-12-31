package worktree_occ

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"io"
	"log"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"syscall"
	"time"

	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/policies/reviewpolicy"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

const verifyStopGrace = time.Second

type verification struct {
	command, head, main, baseRef, baseSHA string
	start                                 time.Time
	templateMS, queueWaitMS               int
	policy                                *reviewpolicy.GateExecutionPolicy
}

func (v verification) setupFailure(err error) worktree.VerifyResult {
	return worktree.VerifyResult{ExitCode: 1, Command: v.command, OutputTail: err.Error(), Reason: "VERIFY_SETUP_FAILED", MatchedRepoPaths: []string{}, SetupMS: v.templateMS + int(time.Since(v.start).Milliseconds()), QueueWaitMS: v.queueWaitMS}
}

func Verify(repo, oid, command string) worktree.VerifyResult {
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	return verifyPrivate(ctx, repo, oid, command, "", 0)
}

func verifyPrivate(ctx context.Context, repo, oid, command, template string, templateMS int) worktree.VerifyResult {
	v := verification{command: command, head: oid, baseRef: vocab.MainRef, start: time.Now(), templateMS: templateMS}
	root, err := os.MkdirTemp("", "bbx-verify-")
	if err != nil {
		return v.setupFailure(err)
	}
	defer removeVerifyTree(root)
	checkout := filepath.Join(root, "checkout")
	if template == "" {
		err = makeVerifyTemplate(repo, oid, checkout)
	} else {
		err = copyVerifyTree(template, checkout)
	}
	if err != nil {
		return v.setupFailure(err)
	}
	result, _ := v.run(ctx, checkout)
	return result
}

func removeVerifyTree(root string) {
	noteVerifyCleanup(os.RemoveAll(root))
}

func makeVerifyTemplate(repo, oid, checkout string) error {
	if err := os.Mkdir(checkout, 0700); err != nil {
		return err
	}
	return materializeVerifyTree(repo, oid, checkout)
}

func VerifyMany(repo, oid string, commands []string, maxParallel *int) (map[string]worktree.VerifyResult, error) {
	unique := slices.Clone(commands)
	slices.Sort(unique)
	unique = slices.Compact(unique)
	results := make(map[string]worktree.VerifyResult, len(unique))
	if len(unique) == 0 {
		return results, nil
	}
	if len(unique) == 1 {
		results[unique[0]] = Verify(repo, oid, unique[0])
		return results, nil
	}
	limit := modelpolicy.GetMaxParallelVerifies()
	if maxParallel != nil {
		limit = *maxParallel
	}
	if limit < 1 {
		return nil, errors.New("Expected a positive verification concurrency limit")
	}
	start := time.Now()
	root, err := os.MkdirTemp("", "bbx-verify-template-")
	template := filepath.Join(root, "checkout")
	if err == nil {
		defer removeVerifyTree(root)
		err = makeVerifyTemplate(repo, oid, template)
	}
	if err != nil {
		for _, command := range unique {
			results[command] = (verification{command: command, start: start}).setupFailure(err)
		}
		return results, nil
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	templateMS := int(time.Since(start).Milliseconds())
	slots := make(chan struct{}, min(limit, len(unique)))
	var workers sync.WaitGroup
	rows := make([]worktree.VerifyResult, len(unique))
	for i, command := range unique {
		slots <- struct{}{}
		workers.Go(func() {
			rows[i] = verifyPrivate(ctx, repo, oid, command, template, templateMS)
			<-slots
		})
	}
	workers.Wait()
	for i, command := range unique {
		results[command] = rows[i]
	}
	return results, ctx.Err()
}

func VerifyCheckout(checkout, command string, p *reviewpolicy.GateExecutionPolicy, configDir string) (worktree.VerifyResult, error) {
	v := verification{command: command, start: time.Now(), policy: p, baseRef: vocab.MainRef}
	if err := ValidateGatePolicy(p); err != nil {
		return worktree.VerifyResult{}, err
	}
	head, headErr := Head(checkout)
	main, baseErr := RefOID(checkout, v.baseRef)
	if err := errors.Join(headErr, baseErr); err != nil {
		return v.setupFailure(err), nil
	}
	v.head, v.main, v.baseSHA = head, main, main
	return v.at(checkout, configDir)
}

func VerifyAt(checkout, command, head, baseRef, baseSHA string, p *reviewpolicy.GateExecutionPolicy, configDir string) (worktree.VerifyResult, error) {
	v := verification{command: command, head: head, main: baseSHA, baseRef: baseRef, baseSHA: baseSHA, policy: p, start: time.Now()}
	return v.at(checkout, configDir)
}

func (v verification) at(checkout, configDir string) (worktree.VerifyResult, error) {
	if configDir == "" {
		configDir = runtimeenv.ResolveConfigDir(nil)
	}
	if v.policy != nil {
		queued := time.Now()
		slot, ms, err := AcquireGateSlot(configDir, *v.policy)
		var timeout *GateQueueTimeout
		if errors.As(err, &timeout) {
			return worktree.VerifyResult{ExitCode: vocab.TurnTimeoutExitCode, Command: v.command, Reason: "VERIFY_TIMEOUT", OutputTail: timeout.Error(), QueueWaitMS: int(time.Since(queued).Milliseconds()), MatchedRepoPaths: []string{}}, nil
		}
		if err != nil {
			if invalid := ValidateGatePolicy(v.policy); invalid != nil {
				return worktree.VerifyResult{}, invalid
			}
			return v.setupFailure(err), nil
		}
		defer slot.Close()
		v.queueWaitMS = ms
		v.start = v.start.Add(time.Since(queued))
	}
	sandbox, err := CowSandboxAt(checkout, v.head, v.baseSHA, v.baseRef, configDir)
	if err != nil {
		return v.setupFailure(err), nil
	}
	defer func() { noteVerifyCleanup(sandbox.Close()) }()
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	result, stopped := v.run(ctx, sandbox.Checkout)
	if stopped {
		noteVerifyCleanup(sandbox.MarkStopped())
	}
	return result, nil
}

func noteVerifyCleanup(err error) {
	if err != nil {
		log.Printf("Verification cleanup failed: %v", err)
	}
}

func (v verification) run(ctx context.Context, checkout string) (worktree.VerifyResult, bool) {
	if v.baseRef != vocab.MainRef {
		main, err := RefOID(checkout, vocab.MainRef)
		if err != nil {
			return v.setupFailure(err), true
		}
		v.main = main
	}
	root := filepath.Dir(checkout)
	writable := filepath.Join(root, "tmp")
	if err := os.Mkdir(writable, 0700); err != nil {
		return v.setupFailure(err), true
	}
	output, err := os.Create(filepath.Join(root, "output"))
	if err != nil {
		return v.setupFailure(err), true
	}
	executing := time.Now()
	result := worktree.VerifyResult{Command: v.command, SetupMS: v.templateMS + int(executing.Sub(v.start).Milliseconds()), QueueWaitMS: v.queueWaitMS, MatchedRepoPaths: []string{}}
	code, note, started, err := v.execute(ctx, checkout, writable, output)
	if !started {
		return v.setupFailure(errors.Join(err, output.Close())), true
	}
	checking := time.Now()
	result.ExecMS = int(checking.Sub(executing).Milliseconds())
	result.ExitCode = code
	if err != nil {
		result.Reason = "VERIFY_EXECUTION_FAILED"
		result.OutputTail = errors.Join(err, output.Close()).Error()
		result.ExitCode = 1
		return result, false
	}
	v.postcheck(checkout, output, note, &result)
	result.PostcheckMS = int(time.Since(checking).Milliseconds())
	return result, true
}

func verifyCache(env map[string]string, cache, writable string) error {
	overrides := runtimeenv.ToolchainEnv(cache, nil)
	overrides["CARGO_TARGET_DIR"] = runtimeenv.ToolchainEnv(filepath.Join(writable, "cache"), nil)["CARGO_TARGET_DIR"]
	for key, value := range overrides {
		if key != "PATH" {
			if err := checkVerifyCache(value); err != nil {
				return err
			}
		}
		env[key] = value
	}
	return nil
}

func checkVerifyCache(dir string) error {
	if err := os.MkdirAll(dir, 0700); err != nil {
		return err
	}
	f, err := os.CreateTemp(dir, ".write-check-")
	if err != nil {
		return err
	}
	_, err = f.Write([]byte{0})
	return errors.Join(err, f.Close(), os.Remove(f.Name()))
}

func verifyEnv(checkout, writable string) ([]string, error) {
	lang, ok := os.LookupEnv("LANG")
	if !ok {
		lang = "en_US.UTF-8"
	}
	env := map[string]string{"LANG": lang, "PORT": "0", "HOME": writable, "TMPDIR": writable, "PYTHONDONTWRITEBYTECODE": "1", "GIT_CEILING_DIRECTORIES": filepath.Dir(checkout)}
	home := runtimeenv.ResolveHostHome(nil)
	for name, subdir := range map[string]string{"RUSTUP_HOME": ".rustup", "CARGO_HOME": ".cargo"} {
		dir := filepath.Join(home, subdir)
		if value, ok := os.LookupEnv(name); ok {
			env[name] = runtimeenv.ExpandHostUser(value, home)
		} else if info, err := os.Stat(dir); err == nil && info.IsDir() {
			env[name] = dir
		}
	}
	cache, err := runtimeenv.ResolveCacheDir("bbx-verify", nil)
	if err != nil || verifyCache(env, cache, writable) != nil {
		err = verifyCache(env, filepath.Join(writable, "cache"), writable)
	}
	var entries []string
	for name, value := range env {
		entries = append(entries, name+"="+value)
	}
	return entries, err
}

func (v verification) execute(ctx context.Context, checkout, writable string, output *os.File) (int, string, bool, error) {
	if err := ctx.Err(); err != nil {
		return 0, "", false, err
	}
	env, err := verifyEnv(checkout, writable)
	if err != nil {
		return 0, "", false, err
	}
	// The command is frozen by the caller's verification contract.
	command := v.command
	cmd := exec.Command("/bin/sh", "-c", command)
	cmd.Dir, cmd.Env, cmd.Stdout, cmd.Stderr = checkout, env, output, output
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	if err := cmd.Start(); err != nil {
		return 0, "", false, err
	}
	done := make(chan verifyExit, 1)
	go func() {
		err := cmd.Wait()
		code := cmd.ProcessState.ExitCode()
		var exit *exec.ExitError
		if errors.As(err, &exit) {
			err = nil
			if status := exit.Sys().(syscall.WaitStatus); status.Signaled() {
				code = -int(status.Signal())
			}
		}
		done <- verifyExit{code, err}
		close(done)
	}()
	code, note, err := waitProcess(ctx, done, output, v.policy)
	if ctx.Err() != nil {
		noteVerifyCleanup(signalVerification(cmd.Process.Pid, syscall.SIGTERM))
		waitUntil(context.Background(), done, verifyStopGrace)
	}
	stopErr := signalVerification(cmd.Process.Pid, syscall.SIGKILL)
	if stopErr == nil {
		<-done
	}
	return code, note, true, errors.Join(err, stopErr)
}

func signalVerification(pid int, sig syscall.Signal) error {
	err := syscall.Kill(-pid, sig)
	if errors.Is(err, syscall.ESRCH) {
		return nil
	}
	return err
}

func pinnedMetadata(checkout string) bool {
	for _, part := range []struct {
		name string
		mode os.FileMode
	}{
		{"", os.ModeDir}, {".git", os.ModeDir}, {".git/HEAD", 0}, {".git/index", 0},
	} {
		info, err := os.Lstat(filepath.Join(checkout, part.name))
		if err != nil || info.Mode().Type() != part.mode {
			return false
		}
	}
	return true
}

func (v verification) pinnedChange(checkout string) (string, error) {
	if !pinnedMetadata(checkout) {
		return "Gate replaced the checkout or its Git metadata.", nil
	}
	symbolic, err := RunGit(checkout, GitOptions{Unchecked: true}, "symbolic-ref", "-q", "HEAD")
	if err != nil || symbolic.ReturnCode > 1 {
		return "", errors.Join(err, fmt.Errorf("symbolic-ref: %s", symbolic.Stderr))
	}
	if symbolic.ReturnCode == 0 {
		return "Gate changed the pinned HEAD.", nil
	}
	return v.pinnedRefsAndIndex(checkout)
}

func (v verification) pinnedRefsAndIndex(checkout string) (string, error) {
	head, err := Head(checkout)
	if err != nil {
		return "", err
	}
	if head != v.head {
		return "Gate changed the pinned HEAD.", nil
	}
	main, err := RefOID(checkout, vocab.MainRef)
	if err != nil {
		return "", err
	}
	if main != v.main {
		return "Gate changed the pinned " + vocab.MainRef + ".", nil
	}
	hidden, err := HiddenTracked(checkout)
	status, statusErr := Output(checkout, "status", "--porcelain=v1", "-z", "--untracked-files=no", "--ignore-submodules=none", "--no-renames")
	if err := errors.Join(err, statusErr); err != nil {
		return "", err
	}
	if len(hidden) > 0 || len(status) != 0 {
		return "Gate changed the tracked checkout or index.", nil
	}
	if v.baseRef != vocab.MainRef {
		base, err := RefOID(checkout, v.baseRef)
		if err != nil {
			return "", err
		}
		if base != v.baseSHA {
			return "Gate changed the pinned " + v.baseRef + ".", nil
		}
	}
	return "", nil
}

func (v verification) postcheck(checkout string, logFile *os.File, note string, result *worktree.VerifyResult) {
	changed, gitErr := v.pinnedChange(checkout)
	var diagnostics []string
	if gitErr != nil {
		result.Reason = "VERIFY_POSTCHECK_FAILED"
		diagnostics = append(diagnostics, "Git postcheck failed: "+gitErr.Error())
	} else if changed != "" {
		result.Reason = "VERIFY_CHECKOUT_CHANGED"
		diagnostics = append(diagnostics, changed)
	}
	_, seekErr := logFile.Seek(0, io.SeekStart)
	facts, readErr := collectLog(logFile, checkout, worktree.VerifyOutputTailBytes)
	if err := errors.Join(seekErr, readErr); err != nil {
		result.Reason = "VERIFY_POSTCHECK_FAILED"
		diagnostics = append(diagnostics, "Log evidence collection failed: "+err.Error())
	} else {
		result.MatchedRepoPaths = facts.paths
	}
	if note != "" {
		diagnostics = append(diagnostics, note)
	}
	if len(diagnostics) > 0 {
		message := "\n" + strings.Join(diagnostics, "\n")
		facts.preview.Feed([]byte(message))
		if _, err := logFile.WriteString(message); err != nil {
			result.Reason = "VERIFY_POSTCHECK_FAILED"
		}
	}
	result.OutputTail = facts.preview.Text()
	if err := logFile.Close(); err != nil {
		result.Reason = "VERIFY_POSTCHECK_FAILED"
		result.OutputTail = cmp.Or(result.OutputTail, err.Error())
	}
	finishVerification(result, facts.empty)
}

func finishVerification(result *worktree.VerifyResult, empty bool) {
	switch {
	case result.Reason == "VERIFY_CHECKOUT_CHANGED" && result.ExitCode == 0:
		result.ExitCode = 1
	case result.Reason != "":
		return
	case result.ExitCode == vocab.TurnTimeoutExitCode:
		result.Reason = "VERIFY_TIMEOUT"
	case result.ExitCode != 0:
		result.Reason = "VERIFY_NONZERO_EXIT"
	case empty:
		result.Reason = "VERIFY_VACUOUS"
		result.Vacuous = true
	default:
		result.OK = true
	}
}
