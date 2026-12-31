package codexrunner

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"time"

	"bbx-go/boxes/codex_runner/client"
	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/boxes/codex_runner/home"
	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/boxes/codex_runner/transport"
	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

var _ runner.CodexRunnerPort = (*CodexRunner)(nil)

type preparedTurn struct {
	request, identity message
	proxy             map[string]string
	policy            guard.TurnSandboxPolicy
	denied            []string
}

func matchesPolicy(policy guard.TurnSandboxPolicy, req guard.TurnSandboxRequest, expected any) bool {
	return policy.ProfileName == req.ProfileName && policy.Role == req.Role && policy.Sandbox == req.Sandbox && policy.CWD == req.CWD && policy.Repo == req.Repo && nullable(policy.TurnTmp) == expected
}

func (r *CodexRunner) resolveSandbox(turn message, binary string) (guard.TurnSandboxPolicy, error) {
	o := r.options
	if o.SandboxResolver == nil {
		return guard.TurnSandboxPolicy{}, errors.New("Missing Codex sandbox resolver")
	}
	var nonce [16]byte
	rand.Read(nonce[:])
	token := strings.TrimPrefix(runtimeenv.SandboxPrefix("turn", o.ConfigDir), "turn-") + hex.EncodeToString(nonce[:])
	profile := runtimeenv.ResolveCodexHome("", "", nil)
	req := guard.TurnSandboxRequest{
		Role: turn["role"].(string), Sandbox: turn["sandbox"].(string), CWD: turn["cwd"].(string), Repo: turn["repo"].(string),
		ConfigDir: &o.ConfigDir, CodexHome: &profile, CodexBin: &binary, ProfileName: "bbx_turn_" + token,
	}
	if guardpolicy.GetGuardPolicy().Sandboxes[req.Sandbox].PrivateTmp {
		tmp := filepath.Join(runtimeenv.ResolveCanonicalPath(o.TurnTmpRoot), "turn-"+token)
		req.TurnTmp = &tmp
	}
	expected := nullable(req.TurnTmp)
	policy, err := o.SandboxResolver(req)
	if err == nil && !matchesPolicy(policy, req, expected) {
		return guard.TurnSandboxPolicy{}, errors.New("Sandbox policy does not match this Codex turn")
	}
	return policy, err
}

func (r *CodexRunner) prepare(req runner.TurnRequest, id *string) (preparedTurn, error) {
	var p preparedTurn
	turn, err := protocol.Request(req)
	if err != nil {
		return p, err
	}
	turn["request_id"] = nullable(id)
	o := r.options
	p.proxy, err = home.ProxyPreflight(o.ProxyCheck)
	if err != nil {
		return p, err
	}
	binary, err := home.Executable()
	if err != nil {
		return p, err
	}
	if _, err := home.CheckedBinPaths(o.ConfigDir, &binary); err != nil {
		return p, err
	}
	p.policy, err = r.resolveSandbox(turn, binary)
	if err != nil {
		return p, err
	}
	turn["sandbox_policy"] = p.policy.ToDict()
	var host map[string]struct{}
	if o.SeatbeltDeniedPaths != nil {
		config := o.ConfigDir
		host, err = o.SeatbeltDeniedPaths(&config)
		if err != nil {
			return p, err
		}
	}
	p.denied = home.PoolDeniedPaths(o.ConfigDir, host)
	digest, err := home.NativeConfigDigest(o.ConfigDir, p.denied)
	if err != nil {
		return p, err
	}
	p.identity = message{"codex": binary, "snapshot_root": o.SnapshotRoot, "proxy_digest": home.ProxyDigest(p.proxy), "config_digest": digest}
	p.request = message{"action": "run", "identity": p.identity, "turn": turn}
	return p, nil
}

func (r *CodexRunner) gate(deadline time.Time, check runner.CancelCheck) (*os.File, error) {
	for {
		lock, err := r.tryLock(transport.LaunchLock, true)
		if lock != nil || err != nil {
			return lock, err
		}
		if !pollBefore(deadline) {
			return nil, errors.New("Codex pool launch lock is busy")
		}
		if err := transport.CheckCancelled(check); err != nil {
			return nil, err
		}
	}
}

func (r *CodexRunner) ensure(p preparedTurn, check runner.CancelCheck) error {
	if err := transport.CheckCancelled(check); err != nil {
		return err
	}
	deadline := time.Now().Add(runner.PoolStartupTimeoutSec * time.Second)
	if err := home.PrivateDirectory(r.options.ConfigDir); err != nil {
		return err
	}
	gate, err := r.gate(deadline, check)
	if err != nil {
		return err
	}
	defer gate.Close()
	if err := runtimeenv.VerifyCurrentSnapshot(r.options.SnapshotRoot); err != nil {
		return err
	}
	return r.rotate(p, check, deadline)
}

func samePool(status, identity message) bool {
	for key, value := range identity {
		if status[key] != value {
			return false
		}
	}
	return true
}

// Keep the launch gate across rotation. A replacement must wait for every
// previously observed process even when its lock has already been released.
func (r *CodexRunner) rotate(p preparedTurn, check runner.CancelCheck, deadline time.Time) error {
	interval := defaults.ControlTimeout
	if check != nil {
		interval = defaults.CancelPoll
	}
	o := r.options
	observed := processes{}
	for time.Now().Before(deadline) {
		if err := transport.CheckCancelled(check); err != nil {
			return err
		}
		status := transport.Control(o.Transport, o.ConfigDir, "status", min(interval, time.Until(deadline)))
		if err := observed.observe(status); err != nil {
			return err
		}
		if status["running"] == true && status["stopping"] != true {
			if samePool(status, p.identity) {
				return nil
			}
			if err := transport.CheckCancelled(check); err != nil {
				return err
			}
			stop := transport.Control(o.Transport, o.ConfigDir, "stop", min(interval, time.Until(deadline)))
			if err := observed.observe(stop); err != nil {
				return err
			}
		}
		lock, err := r.tryLock(transport.Lock, true)
		if err != nil {
			return err
		}
		if lock != nil {
			if err := transport.CheckCancelled(check); err != nil {
				lock.Close()
				return err
			}
			if observed.gone() && time.Now().Before(deadline) {
				defer lock.Close()
				return o.Transport.Launch(o.ConfigDir, lock, p.identity, p.proxy, deadline, p.denied, check)
			}
			lock.Close()
		}
		pollBefore(deadline)
	}
	return errors.New("Codex pool is still starting or draining")
}

func (r *CodexRunner) run(p preparedTurn, req runner.TurnRequest, starts *client.StartReport) (runner.TurnResult, error) {
	mark := func() error {
		if req.Budget != nil {
			starts.Pending = &req.Budget.AttemptID
		}
		starts.Dispatched = true
		return nil
	}
	conn, stream, err := transport.Exchange(r.options.Transport, r.options.ConfigDir, p.request, defaults.ControlTimeout, req.CancelCheck, mark)
	if err != nil {
		return runner.TurnResult{}, err
	}
	defer conn.Close()
	session := client.New(conn, r.options.ConfigDir, r.options.ApprovalHandler, controlWindow())
	defer session.Close()
	response, err := session.Receive(stream, req, starts, p.policy)
	if err != nil {
		return runner.TurnResult{}, err
	}
	return protocol.Result(req, response)
}

func domainFailure(req runner.TurnRequest, err *vocab.BbxError) (runner.TurnResult, error) {
	return runner.NewTurnResult(runner.TurnResult{SessionID: req.SessionID, ExitCode: err.ExitCode, Phase: err.Phase, Reason: err.Code, Detail: err.Error()})
}

func (r *CodexRunner) RunTurn(req runner.TurnRequest, id *string) (runner.TurnResult, error) {
	var starts client.StartReport
	if transport.CheckCancelled(req.CancelCheck) != nil {
		return starts.Interrupted(req, 130, "turn_cancelled", "", nil), nil
	}
	p, err := r.prepare(req, id)
	var domain *vocab.BbxError
	if err != nil {
		if errors.As(err, &domain) {
			return domainFailure(req, domain)
		}
		return runner.NewTurnResult(runner.TurnResult{SessionID: req.SessionID, ExitCode: 64, Phase: "preflight", Reason: "invalid_codex_request", Detail: err.Error()})
	}
	err = r.ensure(p, req.CancelCheck)
	if errors.As(err, &domain) {
		return domainFailure(req, domain)
	}
	if err == nil {
		var result runner.TurnResult
		result, err = r.run(p, req, &starts)
		if err == nil {
			return result, nil
		}
	}
	var uncertain *client.CancelUnconfirmed
	if errors.As(err, &uncertain) {
		return uncertain.Result, nil
	}
	if errors.Is(err, transport.ErrTurnCancelled) {
		return starts.Interrupted(req, 130, "turn_cancelled", "", nil), nil
	}
	return starts.Interrupted(req, vocab.TempFailureExitCode, "pool_unavailable", err.Error(), nil), nil
}
