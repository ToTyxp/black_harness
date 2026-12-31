package daemon

import (
	"context"
	"crypto/subtle"
	"net"

	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/contracts/ports/runner"
)

func stopReply(proof runner.StopConfirmation) message {
	var unstarted any
	if id := proof.Unstarted; id != nil {
		unstarted = message{"request_id": id.RequestID, "attempt_id": id.AttemptID, "lease_id": id.LeaseID, "generation": id.Generation}
	}
	return message{"confirmed": proof.Confirmed, "reason": proof.Reason, "pool_instance_id": nullable(proof.PoolInstanceID), "thread_id": nullable(proof.ThreadID), "turn_id": nullable(proof.TurnID), "unstarted": unstarted}
}

type runHandler func(context.Context, message, *turnConnection) error

func (p *pool) session(ctx context.Context, conn net.Conn, run runHandler) error {
	defer conn.Close()
	c := newConnection(conn)
	timeout := defaults.PoolRequestTimeout
	req, err := c.reader.Read(&timeout, nil)
	if err != nil {
		return err
	}
	token, ok := req["token"].(string)
	if !ok {
		return nil
	}
	action, _ := req["action"].(string)
	observer := subtle.ConstantTimeCompare([]byte(token), []byte(p.observerToken)) == 1
	if observer {
		if action != "status" {
			return nil
		}
	} else if subtle.ConstantTimeCompare([]byte(token), []byte(p.token)) != 1 {
		return nil
	}
	switch action {
	case "status", "stop":
		p.Lock()
		if action == "stop" {
			p.stop("pool_draining")
		}
		status := p.status(observer)
		p.Unlock()
		return c.send(ctx, status)
	case "interrupt", "confirm_stopped":
		return c.send(ctx, stopReply(p.control(ctx, req)))
	case "run":
		return run(ctx, req, c)
	}
	return nil
}
