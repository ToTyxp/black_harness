package worktree_occ

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"testing"
	"time"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func verifyRepo(t *testing.T) (string, string) {
	t.Helper()
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("BBX_CONFIG_DIR", filepath.Join(home, "config"))
	t.Setenv("BBX_CACHE_DIR", filepath.Join(home, "cache"))
	repo := gitTestRepo(t)
	return repo, gitTestCommit(t, repo, "base.txt", "frozen\n")
}

func TestVerificationContract(t *testing.T) {
	repo, head := verifyRepo(t)
	data, err := os.ReadFile("../../tests/fixtures/occverify.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Command, Reason, Tail string
			OK                    bool
			Exit                  int
			Paths                 []string
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatalf("cases: %v", err)
	}
	var commands []string
	for _, tc := range fixture.Cases {
		commands = append(commands, tc.Command)
	}
	commands = append(commands, commands[0])
	count := 2
	rows, err := VerifyMany(repo, head, commands, &count)
	if err != nil || len(rows) != len(fixture.Cases) {
		t.Fatalf("batch %v %v", rows, err)
	}
	for _, tc := range fixture.Cases {
		got := rows[tc.Command]
		if got.Command != tc.Command || got.Reason != tc.Reason || got.OK != tc.OK || got.Vacuous || got.ExitCode != tc.Exit || got.OutputTail != tc.Tail || !slices.Equal(got.MatchedRepoPaths, tc.Paths) || got.Validate() != nil {
			t.Errorf("got %+v want %+v: %v", got, tc, got.Validate())
		}
	}
	if line := gitTestLine(t, repo, "ls-files", "-v"); line != "H base.txt" {
		t.Fatalf("real checkout modified: %q", line)
	}
}

func TestVerifyDispatch(t *testing.T) {
	repo, head := verifyRepo(t)
	if rows, err := VerifyMany(repo, head, nil, nil); err != nil || len(rows) != 0 {
		t.Errorf("empty %v %v", rows, err)
	}
	const cmd = "git ls-files"
	if rows, err := VerifyMany(repo, head, []string{cmd, cmd}, nil); err != nil || !rows[cmd].OK {
		t.Errorf("single %v %v", rows, err)
	}
	zero := 0
	if _, err := VerifyMany(repo, head, []string{"a", "b"}, &zero); err == nil {
		t.Error("invalid limit")
	}
	if rows, err := VerifyMany(repo, "invalid", []string{"a", "b"}, nil); err != nil || rows["a"].Reason != "VERIFY_SETUP_FAILED" || rows["b"].Reason != "VERIFY_SETUP_FAILED" {
		t.Errorf("setup %+v %v", rows, err)
	}
	if got := Verify(repo, "missing", cmd); got.Reason != "VERIFY_SETUP_FAILED" {
		t.Fatalf("missing ref %+v", got)
	}
	if got := Verify(repo, head, "git rev-parse --verify refs/heads/missing"); got.Reason != "VERIFY_NONZERO_EXIT" || got.ExitCode == 0 {
		t.Errorf("nonzero %+v", got)
	}
	if err := makeVerifyTemplate(repo, head, repo); err == nil {
		t.Error("reused checkout")
	}
	t.Setenv("TMPDIR", filepath.Join(t.TempDir(), "missing"))
	if got := Verify(repo, head, cmd); got.Reason != "VERIFY_SETUP_FAILED" {
		t.Errorf("bad tmp %+v", got)
	}
}

func TestVerifyAtSlotAndCheckout(t *testing.T) {
	repo, head := verifyRepo(t)
	config := t.TempDir()
	bad := gateConfig(0)
	if _, err := VerifyCheckout(repo, "git ls-files", &bad, config); err == nil {
		t.Error("invalid policy")
	}
	if _, err := VerifyAt(repo, "git ls-files", head, vocab.MainRef, head, &bad, config); err == nil {
		t.Error("invalid pinned policy")
	}
	if got, err := VerifyCheckout(filepath.Join(t.TempDir(), "missing"), "git ls-files", nil, config); err != nil || got.Reason != "VERIFY_SETUP_FAILED" {
		t.Fatalf("missing repo: %+v %v", got, err)
	}
	if got, err := VerifyAt(repo, "git ls-files", "bad", vocab.MainRef, head, nil, ""); err != nil || got.Reason != "VERIFY_SETUP_FAILED" {
		t.Fatalf("bad head: %+v %v", got, err)
	}
	p := gateConfig(1)
	if got, err := VerifyCheckout(repo, "git ls-files", &p, config); err != nil || !got.OK || got.OutputTail != "base.txt\n" {
		t.Fatalf("fresh %+v %v", got, err)
	}
	gitTestLine(t, repo, "branch", "parent", head)
	if got, err := VerifyAt(repo, "git ls-files", head, "refs/heads/parent", head, nil, config); err != nil || !got.OK {
		t.Fatalf("non-main base: %+v %v", got, err)
	}
	slot, _, err := AcquireGateSlot(config, p)
	if err != nil {
		t.Fatal(err)
	}
	defer slot.Close()
	if got, err := VerifyAt(repo, "git ls-files", head, vocab.MainRef, head, &p, config); err != nil || got.Reason != "VERIFY_TIMEOUT" || got.QueueWaitMS < 1 || got.SetupMS != 0 || got.ExecMS != 0 {
		t.Errorf("queue: %+v %v", got, err)
	}
	if got, err := VerifyAt(repo, "git ls-files", head, vocab.MainRef, head, &p, slot.Name()); err != nil || got.Reason != "VERIFY_SETUP_FAILED" {
		t.Errorf("slot IO: %+v %v", got, err)
	}
}

func TestVerifyRuntimeBoundary(t *testing.T) {
	repo, head := verifyRepo(t)
	v := verification{command: "git ls-files", head: head, baseRef: vocab.MainRef, start: time.Now()}
	ctx := t.Context()
	work := t.TempDir()
	if err := os.Mkdir(filepath.Join(os.Getenv("HOME"), ".cargo"), 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("RUSTUP_HOME", "~/rust")
	t.Setenv("PRIVATE_MARKER", "must not forward")
	t.Setenv("LANG", "")
	if err := os.Unsetenv("LANG"); err != nil {
		t.Fatal(err)
	}
	env, err := verifyEnv(repo, work)
	if err != nil || !slices.Contains(env, "HOME="+work) || !slices.Contains(env, "TMPDIR="+work) || !slices.Contains(env, "LANG=en_US.UTF-8") || slices.Contains(env, "PRIVATE_MARKER=must not forward") {
		t.Fatalf("toolchain %+v %v", env, err)
	}
	file := filepath.Join(work, "file")
	if err := os.WriteFile(file, nil, 0600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("BBX_CACHE_DIR", file)
	if env, err := verifyEnv(repo, work); err != nil || !strings.Contains(strings.Join(env, " "), work+"/cache") {
		t.Errorf("local cache %+v %v", env, err)
	}
	if _, _, started, err := v.execute(ctx, repo, file, nil); err == nil || started {
		t.Errorf("bad cache %v %v", started, err)
	}
	if _, _, started, err := v.execute(ctx, filepath.Join(repo, "missing"), work, nil); err == nil || started {
		t.Errorf("launch %v %v", started, err)
	}
	locked := t.TempDir()
	if err := os.Chmod(locked, 0500); err != nil {
		t.Fatal(err)
	}
	defer os.Chmod(locked, 0700)
	if err := checkVerifyCache(locked); err == nil {
		t.Error("cache write probe skipped")
	}
	cancelled, cancel := context.WithCancel(ctx)
	cancel()
	if got, safe := v.run(cancelled, filepath.Join(t.TempDir(), "checkout")); got.Reason != "VERIFY_SETUP_FAILED" || !safe {
		t.Errorf("cancelled %v %v", got, safe)
	}
	for _, blocked := range []string{"tmp", "output"} {
		root := t.TempDir()
		if err := os.Mkdir(filepath.Join(root, blocked), 0700); err != nil {
			t.Fatal(err)
		}
		if got, safe := v.run(ctx, filepath.Join(root, "checkout")); got.Reason != "VERIFY_SETUP_FAILED" || !safe {
			t.Errorf("setup %s %v %v", blocked, got, safe)
		}
	}
	v.baseRef = "refs/heads/parent"
	if got, safe := v.run(ctx, filepath.Join(t.TempDir(), "missing")); got.Reason != "VERIFY_SETUP_FAILED" || !safe {
		t.Errorf("ref failure %v %v", got, safe)
	}
}

func TestVerificationCancellation(t *testing.T) {
	repo, head := verifyRepo(t)
	path := filepath.Join(repo, "pipe")
	if err := syscall.Mkfifo(path, 0600); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	v := verification{command: "git hash-object pipe", head: head, baseRef: vocab.MainRef, start: time.Now()}
	type outcome struct {
		result worktree.VerifyResult
		safe   bool
	}
	done := make(chan outcome, 1)
	go func() { got, safe := v.run(ctx, repo); done <- outcome{got, safe} }()
	for {
		fd, err := syscall.Open(path, syscall.O_WRONLY|syscall.O_NONBLOCK, 0)
		if err == nil {
			cancel()
			defer syscall.Close(fd)
			break
		}
		if !errors.Is(err, syscall.ENXIO) || ctx.Err() != nil {
			t.Fatalf("verification failed to open pipe: %v %v", err, ctx.Err())
		}
		time.Sleep(time.Millisecond)
	}
	got := <-done
	if got.safe || got.result.Reason != "VERIFY_EXECUTION_FAILED" || !strings.Contains(got.result.OutputTail, context.Canceled.Error()) {
		t.Errorf("unexpected cancellation: %+v", got)
	}
}

func TestVerifyPostcheck(t *testing.T) {
	repo, head := verifyRepo(t)
	v := verification{head: head, main: head, baseRef: vocab.MainRef}
	if reason, err := v.pinnedChange(t.TempDir()); err != nil || !strings.Contains(reason, "metadata") {
		t.Errorf("metadata: %v %v", reason, err)
	}
	if reason, err := v.pinnedChange(repo); err != nil || !strings.Contains(reason, "HEAD") {
		t.Errorf("symbolic: %v %v", reason, err)
	}
	gitTestLine(t, repo, "checkout", "--detach", head)
	v.head = "old"
	if reason, err := v.pinnedChange(repo); err != nil || !strings.Contains(reason, "HEAD") {
		t.Errorf("moved: %v %v", reason, err)
	}
	v.head = head
	v.main = "old"
	if reason, err := v.pinnedChange(repo); err != nil || !strings.Contains(reason, vocab.MainRef) {
		t.Errorf("main: %v %v", reason, err)
	}
	v.main = head
	v.baseRef = "refs/heads/other"
	v.baseSHA = head
	if reason, err := v.pinnedChange(repo); err != nil || !strings.Contains(reason, v.baseRef) {
		t.Errorf("other: %v %v", reason, err)
	}
	v.baseRef = "bad\x00ref"
	if _, err := v.pinnedChange(repo); err == nil {
		t.Error("bad ref accepted")
	}
	v.baseRef = vocab.MainRef
	file, err := os.CreateTemp(t.TempDir(), "log")
	if err != nil {
		t.Fatal(err)
	}
	file.Close()
	r := worktree.VerifyResult{ExitCode: 7}
	v.postcheck(repo, file, "", &r)
	if r.Reason != "VERIFY_POSTCHECK_FAILED" || r.ExitCode != 7 || !strings.Contains(r.OutputTail, "Log evidence") {
		t.Errorf("closed log %+v", r)
	}
	if err := os.WriteFile(filepath.Join(repo, ".git", "index"), []byte("bad"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := v.pinnedChange(repo); err == nil {
		t.Error("broken index accepted")
	}
	logFile, err := os.CreateTemp(t.TempDir(), "log")
	if err != nil {
		t.Fatal(err)
	}
	r = worktree.VerifyResult{ExitCode: 0}
	v.postcheck(repo, logFile, "timeout", &r)
	if r.Reason != "VERIFY_POSTCHECK_FAILED" || r.ExitCode != 0 || !strings.Contains(r.OutputTail, "Git postcheck failed") || !strings.Contains(r.OutputTail, "timeout") {
		t.Errorf("broken Git metadata %+v", r)
	}
	if _, err := v.pinnedRefsAndIndex(gitTestRepo(t)); err == nil {
		t.Error("empty HEAD accepted")
	}
	gitTestLine(t, repo, "symbolic-ref", vocab.MainRef, "refs/heads/indirect")
	if _, err := v.pinnedChange(repo); err == nil {
		t.Error("indirect main ref accepted")
	}
	t.Setenv("PATH", t.TempDir())
	if _, err := v.pinnedChange(repo); err == nil {
		t.Error("missing git accepted")
	}
	noteVerifyCleanup(os.ErrClosed)
	for _, tc := range []struct {
		code   int
		reason string
	}{{0, "VERIFY_VACUOUS"}, {vocab.TurnTimeoutExitCode, "VERIFY_TIMEOUT"}} {
		r := worktree.VerifyResult{ExitCode: tc.code}
		finishVerification(&r, true)
		if r.OK || r.Reason != tc.reason || r.Vacuous != (tc.code == 0) {
			t.Errorf("result %+v", r)
		}
	}
}

func TestVerifyCheckoutEmptyPaths(t *testing.T) {
	repo, _ := verifyRepo(t)
	for _, command := range []string{"git status --porcelain", "git diff --exit-code HEAD HEAD"} {
		result, err := VerifyCheckout(repo, command, nil, t.TempDir())
		if err != nil || !result.OK {
			t.Fatalf("%s: %+v %v", command, result, err)
		}
		row, err := RecordMap(result)
		paths, ok := row["matched_repo_paths"].([]any)
		if err != nil || !ok || paths == nil || len(paths) != 0 {
			t.Errorf("%s: empty paths = %#v %v", command, row["matched_repo_paths"], err)
		}
	}
}
