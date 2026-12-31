// Package detach keeps a turn's routes until every owned thread is settled.
package detach

import (
	"context"
	"errors"
	"log"
	"slices"
	"sync"
	"time"

	"bbx-go/boxes/codex_runner/appserver"
	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/boxes/codex_runner/protocol"
)

type RPC interface {
	Call(context.Context, string, protocol.Message) (protocol.Message, error)
	Respond(protocol.Message, protocol.Message) error
	Done() <-chan struct{}
	ThreadIDs(*appserver.TurnRoute) []string
	ForgetIfIdle(*appserver.TurnRoute, appserver.RouteSnapshot) bool
}

type Owner interface {
	SessionID() string
	TurnID() string
	StartEvidence() (needsStart, replied, rejected bool, tid string, observed []string)
	RegisterStart(tid string) error
	SetStartUnknown(bool)
	CancelStart()
}

func resolveStart(turn Owner, route *appserver.TurnRoute) bool {
	needed, replied, rejected, tid, observed := turn.StartEvidence()
	switch {
	case !needed:
		return true
	case replied && tid != "":
		route.Started(turn.SessionID(), tid)
	case len(observed) == 1:
		tid = observed[0]
	case len(observed) == 0 && replied && rejected:
		turn.SetStartUnknown(false)
		return true
	default:
		turn.SetStartUnknown(true)
		return false
	}
	if err := turn.RegisterStart(tid); err != nil {
		// Persistence initiates draining. The route still owns the interrupt target.
		log.Printf("Cannot persist start: %v", err)
	}
	return true
}

func seen(keys map[appserver.TurnKey]bool, sid string) bool {
	for key := range keys {
		if key.ThreadID == sid {
			return true
		}
	}
	return false
}

func inspect(ctx context.Context, app RPC, route *appserver.TurnRoute, sid, root, turnID string) bool {
	page, err := app.Call(ctx, "thread/turns/list", protocol.Message{"threadId": sid, "itemsView": "notLoaded", "sortDirection": "desc"})
	if err != nil {
		var rejected *appserver.RPCRejected
		var oversized *appserver.RPCOversized
		state := route.Snapshot()
		return (errors.As(err, &rejected) || errors.As(err, &oversized)) && !state.Pending[sid] && seen(state.Completed, sid) && len(state.Active) == 0
	}
	rows, ok := page["data"].([]any)
	if !ok {
		return false
	}
	for i, raw := range rows {
		row, _ := raw.(protocol.Message)
		tid, _ := row["id"].(string)
		if tid == "" {
			return false
		}
		switch {
		case row["status"] == "inProgress":
			route.Started(sid, tid)
		case appserver.IsTerminal(row["status"]):
			state := route.Snapshot()
			current := turnID != "" && row["rootTurnId"] == turnID
			pair := appserver.TurnKey{ThreadID: sid, TurnID: tid}
			if state.Active[pair] || current && state.Children[sid] && (state.Spawned[sid] || i == 0) {
				route.Finished(sid, tid)
			}
		default:
			return false
		}
	}
	state := route.Snapshot()
	return !state.Pending[sid] && (sid == root || seen(state.Completed, sid) || seen(state.Active, sid))
}

func stable(state appserver.RouteSnapshot, rev int, threads []string) bool {
	for child := range state.Children {
		if !slices.Contains(threads, child) {
			return false
		}
	}
	return state.Revision == rev && len(state.Active) == 0
}

func cleanup(ctx context.Context, app RPC, method string, threads []string) error {
	var wg sync.WaitGroup
	results := make([]error, len(threads))
	for i, sid := range threads {
		wg.Go(func() { _, results[i] = app.Call(ctx, method, protocol.Message{"threadId": sid}) })
	}
	wg.Wait()
	return errors.Join(results...)
}

func settle(ctx context.Context, app RPC, route *appserver.TurnRoute, turn Owner, interrupted map[appserver.TurnKey]bool) (bool, error) {
	threads := app.ThreadIDs(route)
	resolved := resolveStart(turn, route)
	root, turnID := turn.SessionID(), turn.TurnID()
	var wg sync.WaitGroup
	checks := make([]bool, len(threads))
	// Interrupt known turns concurrently with potentially slow rollout reads.
	for pair := range route.Snapshot().Active {
		if !interrupted[pair] {
			interrupted[pair] = true
			wg.Go(func() {
				_, _ = app.Call(ctx, "turn/interrupt", protocol.Message{"threadId": pair.ThreadID, "turnId": pair.TurnID})
			})
		}
	}
	for i, sid := range threads {
		wg.Go(func() { checks[i] = inspect(ctx, app, route, sid, root, turnID) })
	}
	wg.Wait()
	state := route.Snapshot()
	if !resolved || len(state.Active) > 0 || len(state.Pending) > 0 || slices.Contains(checks, false) {
		return false, nil
	}
	if turnID != "" && !state.Completed[appserver.TurnKey{ThreadID: root, TurnID: turnID}] {
		return false, nil
	}
	for _, method := range []string{"thread/backgroundTerminals/clean", "thread/unsubscribe"} {
		if !stable(route.Snapshot(), state.Revision, threads) {
			return false, nil
		}
		if err := cleanup(ctx, app, method, threads); err != nil {
			return false, err
		}
	}
	return stable(route.Snapshot(), state.Revision, threads) && app.ForgetIfIdle(route, state), nil
}

func Run(ctx context.Context, app RPC, route *appserver.TurnRoute, turn Owner) error {
	for _, message := range route.StartDetaching() {
		if _, pending := message["id"]; pending {
			_ = app.Respond(message, nil)
		}
	}
	interrupted := map[appserver.TurnKey]bool{}
	for {
		changed := route.Snapshot().Changed
		select {
		case <-app.Done():
			return errors.New("App-server disconnected")
		default:
		}
		done, err := settle(ctx, app, route, turn, interrupted)
		if err != nil {
			return err
		}
		if done {
			turn.CancelStart()
			return nil
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-app.Done():
		case <-changed:
		case <-time.After(defaults.CancelPoll):
		}
	}
}
