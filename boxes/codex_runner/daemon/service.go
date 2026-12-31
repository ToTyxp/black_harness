package daemon

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"sync"
	"syscall"
	"time"

	"bbx-go/boxes/codex_runner/appserver"
	"bbx-go/boxes/codex_runner/catalog"
	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/boxes/codex_runner/home"
	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/boxes/codex_runner/transport"
)

const observerFile = "pool-observer.json"

type service struct {
	*broker
	proxy       map[string]string
	denied      []string
	codex, dir  string
	diagnostics io.Writer
}

func bootstrap(config, codex, snapshot string, in io.Reader, diagnostics io.Writer) (*service, error) {
	line, _ := bufio.NewReader(io.LimitReader(in, protocol.MessageLimit+1)).ReadBytes('\n')
	boot, err := protocol.DecodeFrame(line)
	if err != nil {
		return nil, err
	}
	const bad = protocol.PoolProtocolError("Invalid pool bootstrap payload")
	settings, ok := boot["proxy"].(message)
	paths, list := boot["denied_paths"].([]any)
	if !ok || !list {
		return nil, bad
	}
	proxy := make(map[string]string, len(settings))
	for k, v := range settings {
		value, ok := v.(string)
		if !ok {
			return nil, bad
		}
		proxy[k] = value
	}
	denied := make([]string, len(paths))
	for i, v := range paths {
		path, ok := v.(string)
		if !ok {
			return nil, bad
		}
		denied[i] = path
	}
	digest, err := home.NativeConfigDigest(config, denied)
	if err != nil {
		return nil, err
	}
	identity := message{"codex": codex, "snapshot_root": snapshot, "proxy_digest": home.ProxyDigest(proxy), "config_digest": digest}
	return &service{broker: &broker{pool: newPool(config, identity)}, proxy: proxy, denied: denied, codex: codex, diagnostics: diagnostics}, nil
}

func unlink(path string) error {
	err := syscall.Unlink(path)
	if os.IsNotExist(err) {
		return nil
	}
	return err
}

func writeAddress(path, socket, token string) error {
	data, err := protocol.Encode(message{"socket_path": socket, "token": token})
	if err != nil {
		return err
	}
	return home.WritePrivate(path, data)
}

// Observer publication is best-effort. A diagnostic is written before the
// control state so startup callers see the warning even on successful launch.
func (s *service) observer(socket string) {
	path := filepath.Join(s.config, observerFile)
	operation := "remove"
	var err error
	if socket == "" {
		err = unlink(path)
	} else {
		operation = "write"
		err = writeAddress(path, socket, s.observerToken)
	}
	if err != nil {
		fmt.Fprintf(s.diagnostics, "Cannot %s pool observer credentials: %v\n", operation, err)
	}
}

func (s *service) start(ctx context.Context) error {
	s.Lock()
	app := s.child.(*appserver.AppServer)
	if app.PID() != 0 {
		app = appserver.NewAppServer(s.config, s.instance)
	}
	s.Unlock()
	err := app.Start(ctx, s.codex, s.dir, s.proxy)
	s.Lock()
	s.child = app
	models := catalog.New(app, s.model)
	s.catalog = models
	s.Unlock()
	if err != nil {
		return err
	}
	return models.EnsureModelCatalog(ctx, s.model)
}

func (s *service) teardown() error {
	s.Lock()
	s.stop("pool_draining")
	s.forgetPersisted()
	s.Unlock()
	s.observer("")
	err := unlink(filepath.Join(s.config, protocol.State))
	if s.catalog != nil {
		s.catalog.CloseCatalogRefresh()
	}
	return errors.Join(err, s.waitShutdown())
}

func (s *service) serve(ctx context.Context) (err error) {
	if err = home.PrivateDirectory(s.config); err != nil {
		return err
	}
	s.observer("")
	defer func() { err = errors.Join(err, s.teardown()) }()
	s.dir, err = home.PrepareHome(s.config, s.proxy, s.denied, &s.codex)
	if err != nil {
		return err
	}
	s.effort = home.InheritedEffort(s.dir)
	s.model = home.InheritedModel(s.dir)
	if err = s.start(ctx); err != nil {
		return err
	}
	return s.listen(ctx)
}
func (s *service) listen(ctx context.Context) error {
	socket, err := transport.NewSocketPath(s.config)
	if err != nil {
		return err
	}
	listener, err := net.ListenUnix("unix", &net.UnixAddr{Name: socket, Net: "unix"})
	if err != nil {
		return err
	}
	defer listener.Close()
	return s.publish(ctx, listener, socket)
}

func (s *service) publish(ctx context.Context, listener net.Listener, socket string) error {
	if err := os.Chmod(socket, 0600); err != nil {
		return err
	}
	s.observer(socket)
	if err := writeAddress(filepath.Join(s.config, protocol.State), socket, s.token); err != nil {
		return err
	}
	return s.listenLoop(ctx, listener)
}

func (s *service) listenLoop(ctx context.Context, listener net.Listener) error {
	// Draining a pool lets admitted turns finish. The context is canceled after
	// the listener closes so the final status reply can still reach the caller.
	sessions, cancel := context.WithCancel(context.WithoutCancel(ctx))
	defer cancel()
	var clients sync.WaitGroup
	failed := make(chan error, 1)
	done := make(chan struct{})
	go func() {
		defer close(done)
		for {
			conn, err := listener.Accept()
			if err != nil {
				failed <- err
				return
			}
			clients.Go(func() { _ = s.session(sessions, conn, s.runTurn) })
		}
	}()
	err := s.monitor(ctx, failed)
	listener.Close()
	<-done
	grace := time.AfterFunc(defaults.PoolRequestTimeout, cancel)
	clients.Wait()
	grace.Stop()
	return err
}

func (s *service) monitor(ctx context.Context, failed <-chan error) error {
	shutdown := ctx.Done()
	for {
		if err := s.supervise(func() error { return s.start(ctx) }); err != nil {
			return err
		}
		s.Lock()
		reader := s.child.Done()
		if closed(reader) && s.phase == open {
			s.stop("app_server_error")
		}
		if s.stopping || s.phase != open {
			reader = nil
		}
		idle := time.Since(s.lastFinished) >= defaults.PoolIdleTimeout
		finish := len(s.turns) == 0 && len(s.pending) == 0 && (s.stopping || idle)
		s.Unlock()
		if finish {
			return nil
		}
		select {
		case <-shutdown:
			shutdown = nil
			s.Lock()
			s.stop("pool_draining")
			s.Unlock()
		case err := <-failed:
			return err
		case <-s.changed:
		case <-reader:
		case <-time.After(defaults.PoolIdlePoll):
		}
	}
}

// ServeUnix runs one inherited pool. The caller owns the launch lock until
// this returns and supplies only the private bootstrap frame and diagnostics.
func ServeUnix(ctx context.Context, config, codex, snapshot string, in io.Reader, stderr io.Writer) error {
	s, err := bootstrap(config, codex, snapshot, in, stderr)
	if err != nil {
		return err
	}
	if state, err := protocol.ReadState(config); err == nil {
		if path, ok := state["socket_path"].(string); ok {
			_ = transport.RemoveSocket(config, path)
		}
	}
	if err = unlink(filepath.Join(config, protocol.State)); err != nil {
		return err
	}
	_ = transport.RemoveSocket(config, filepath.Join(config, transport.SocketName))
	return s.serve(ctx)
}
