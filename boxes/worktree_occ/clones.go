package worktree_occ

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"sync"

	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

const (
	cowCache   = "bbx-cow"
	cowStaging = ".staging-cow"
	cowLock    = ".cow.lock"
)

// CowSandbox owns one detached checkout. Close releases the checkout lock.
// MarkStopped confirms that no launched process can still use the checkout.
// Cleanup needs both events, in either order.
type CowSandbox struct {
	Checkout string

	mu       sync.Mutex
	root     string
	identity os.FileInfo
	lock     *os.File
	stopped  bool
}

func (s *CowSandbox) remove() error {
	info, err := os.Lstat(s.root)
	if err != nil || !os.SameFile(s.identity, info) {
		return err
	}
	return atomicio.RemoveTreeOwned(s.root)
}

func (s *CowSandbox) MarkStopped() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.stopped {
		return nil
	}
	s.stopped = true
	if s.lock != nil {
		return nil
	}
	lock, status, err := atomicio.TryLockExisting(filepath.Join(s.root, cowLock))
	if err != nil || status != "acquired" {
		return err
	}
	return errors.Join(s.remove(), lock.Close())
}

func (s *CowSandbox) Close() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.lock == nil {
		return nil
	}
	var err error
	if s.stopped {
		err = s.remove()
	}
	err = errors.Join(err, s.lock.Close())
	s.lock = nil
	return err
}

func stageCheckout(cache, prefix string) (*CowSandbox, error) {
	root, err := runtimeenv.ResolveCacheDir(cache, nil)
	if err != nil {
		return nil, err
	}
	if err = os.MkdirAll(root, 0700); err != nil {
		return nil, err
	}
	staging, err := os.MkdirTemp(root, prefix)
	if err != nil {
		return nil, err
	}
	return publishCow(staging)
}

func publishCow(staging string) (result *CowSandbox, err error) {
	defer func() {
		if err != nil {
			err = errors.Join(err, atomicio.RemoveTreeOwned(staging))
		}
	}()
	info, err := os.Lstat(staging)
	if err != nil {
		return nil, err
	}
	lock, err := atomicio.FileLock(filepath.Join(staging, cowLock), true)
	if err != nil {
		return nil, err
	}
	root := filepath.Join(filepath.Dir(staging), cowCache+"-"+strings.TrimPrefix(filepath.Base(staging), cowStaging+"-"))
	if err = os.Rename(staging, root); err != nil {
		return nil, errors.Join(err, lock.Close())
	}
	return &CowSandbox{Checkout: filepath.Join(root, "work"), root: root, identity: info, lock: lock}, nil
}

// CowSandboxAt freezes the supplied commit and optional comparison ref in an
// independent Git repository. An empty baseRef selects refs/heads/main; an
// empty baseSHA leaves that ref absent. No local clone, hardlinks or alternates.
func CowSandboxAt(repo, headSHA, baseSHA, baseRef, configDir string) (*CowSandbox, error) {
	if configDir == "" {
		configDir = runtimeenv.ResolveConfigDir(nil)
	}
	if baseRef == "" {
		baseRef = vocab.MainRef
	}
	s, err := stageCheckout(cowCache, runtimeenv.SandboxPrefix(cowStaging, configDir))
	if err != nil {
		return nil, err
	}
	if err = checkoutAt(s.Checkout, runtimeenv.ResolvePath(repo), headSHA, baseSHA, baseRef); err != nil {
		return nil, errors.Join(err, s.MarkStopped(), s.Close())
	}
	return s, nil
}

func checkoutAt(checkout, repo, head, base, ref string) error {
	format, err := Line(repo, "rev-parse", "--show-object-format")
	if err != nil {
		return err
	}
	if _, err = Git(repo, "init", "--quiet", "--template=", "--object-format="+format, "--", checkout); err != nil {
		return err
	}
	if _, err = Git(checkout, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--", repo, head); err != nil {
		return err
	}
	if _, err = Git(checkout, "checkout", "--quiet", "--detach", head); err != nil {
		return err
	}
	if base != "" {
		if err = pinCowRef(checkout, repo, ref, base, false); err != nil {
			return err
		}
	}
	if ref != vocab.MainRef {
		main, err := RefOID(repo, vocab.MainRef)
		if err != nil || main == "" {
			return err
		}
		// A non-main comparison already has its required base. Main is an
		// optional convenience for review and may move during the fetch.
		return pinCowRef(checkout, repo, vocab.MainRef, main, true)
	}
	return nil
}

func pinCowRef(checkout, repo, ref, oid string, optional bool) error {
	exists, err := CommitExists(checkout, oid)
	if err != nil {
		return err
	}
	if !exists {
		result, err := RunGit(checkout, GitOptions{Unchecked: optional}, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--", repo, oid)
		if err != nil || result.ReturnCode != 0 {
			return err
		}
	}
	_, err = Git(checkout, "update-ref", ref, oid)
	return err
}
