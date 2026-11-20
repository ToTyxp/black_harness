"""Observe gateway transport behaviour from the client side."""


def observe_eviction(stream):
    try:
        data = stream.recv(1)
    except ConnectionResetError:
        return {"observation": "connection_reset", "evicted": True}
    except TimeoutError:
        return {"observation": "timeout", "evicted": False}
    if data == b"":
        return {"observation": "eof", "evicted": True}
    return {"observation": "data", "evicted": False}
