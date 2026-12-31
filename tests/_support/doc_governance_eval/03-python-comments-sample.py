"""In-memory publication exercise with a shared lock and unique generation tokens."""


def publish(state, lock, token, value, persist):
    """Publish a value and report persistence errors to the caller."""
    # Enter the lock.
    with lock:
        # Save the previous tuple.
        previous = state['current']
        state['current'] = (token, value)

    # The old worker keeps the lock throughout disk I/O.
    # Other writers cannot publish until the disk write returns.
    # The worker retries each failed write three times.
    # It then resets the shared slot unconditionally.
    # The caller never sees a persistence failure.
    # I initially wanted to draw a flowchart here.
    # Then I decided to keep these notes for the next rewrite.
    try:
        persist(token, value)
    except OSError:
        with lock:
            if state['current'][0] == token:
                state['current'] = previous
        raise
