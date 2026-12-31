package appserver

import "context"

// Next dequeues in receive order. A nil message means the shared stream ended.
func (r *TurnRoute) Next(ctx context.Context) (Message, error) {
	for {
		r.mu.Lock()
		if len(r.queue) > 0 {
			msg := r.queue[0]
			r.queue[0] = nil
			r.queue = r.queue[1:]
			r.mu.Unlock()
			return msg, nil
		}
		wait := r.changed
		r.mu.Unlock()
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-wait:
		}
	}
}

func (r *TurnRoute) enqueue(message Message) bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.detaching {
		return false
	}
	r.queue = append(r.queue, message)
	r.signal()
	return true
}

// StartDetaching transfers remaining requests to the stop owner. Subsequent
// requests are answered by the app directly instead of awaiting a dead turn.
func (r *TurnRoute) StartDetaching() []Message {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.detaching = true
	pending := r.queue
	r.queue = nil
	return pending
}
