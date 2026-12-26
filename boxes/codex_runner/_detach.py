"""Collect positive stop evidence while retaining exclusive thread routes."""

import asyncio
from contextlib import suppress

from ._defaults import CANCEL_POLL_SEC
from .app_server import TERMINAL, RpcOversized, RpcRejected, turn_id


async def _inspect(turn, sid):
    route = turn.route
    try:
        page = await turn.rpc.call("thread/turns/list", {
            "threadId": sid, "itemsView": "notLoaded", "sortDirection": "desc",
        })
    except (RpcRejected, RpcOversized):
        # Without a usable page only terminal notifications can discharge the route.
        return sid not in route.pending and any(thread == sid for thread, _ in route.completed) and not route.active
    rows = page.get("data")
    if not isinstance(rows, list):
        return False
    # A spawned thread starts at this root. TurnRoute matches evidence across the whole thread.
    for row in rows:
        if not isinstance(row, dict) or not isinstance(tid := row.get("id"), str) or not tid:
            return False
        pair = sid, tid
        if row.get("status") == "inProgress":
            route.started(sid, tid)
        elif row.get("status") in TERMINAL:
            current = turn.turn_id and row.get("rootTurnId") == turn.turn_id
            if pair in route.active or (current and sid in route.children
                                        and (sid in route.spawned or row is rows[0])):
                route.finished(sid, tid)
        else:
            return False
    return sid not in route.pending and (
        sid == turn.sid or any(thread == sid for thread, _ in route.completed | route.active)
    )


def _resolve_start(turn):
    start = turn.start_call
    if start is None:
        return True
    turn._record_observed_start()
    observed = turn._observed_ids()
    if not turn.turn_id and len(observed) == 1:
        turn.turn_id, = observed
    if turn.turn_id:
        return True
    if not start.done() or start.cancelled():
        return False
    if isinstance(start.exception(), RpcRejected):
        turn.start_unknown = False
        return True
    if start.exception() is None and (tid := turn_id(start.result())):
        turn.turn_id = tid
        turn.route.started(turn.sid, tid)
        return True
    return False


async def _interrupt(turn, pair):
    sid, tid = pair
    await turn.rpc.call("turn/interrupt", {"threadId": sid, "turnId": tid})


async def _settle(turn, threads, interrupted):
    route = turn.route
    resolved = _resolve_start(turn)
    # A slow rollout read must not delay an interrupt for an already known turn.
    active = route.active - interrupted
    interrupted.update(active)
    calls = [_inspect(turn, sid) for sid in threads]
    calls.extend(_interrupt(turn, pair) for pair in active)
    replies = await asyncio.gather(*calls, return_exceptions=True)
    checks = replies[:len(threads)]
    if not resolved or route.active or route.pending or any(check is not True for check in checks):
        return False
    if turn.turn_id and (turn.sid, turn.turn_id) not in route.completed:
        return False
    revision = route.revision
    for method in ("thread/backgroundTerminals/clean", "thread/unsubscribe"):
        if route.revision != revision or route.active or not route.children <= threads:
            return False
        await asyncio.gather(*(turn.rpc.call(method, {"threadId": sid}) for sid in threads))
    return revision == route.revision and not route.active and route.children <= threads


async def detach(turn):
    route = turn.route
    route.detaching = True
    while not route.queue.empty():
        message = route.queue.get_nowait()
        if message and "id" in message:
            with suppress(OSError, ValueError):
                turn.rpc.respond(message)
    interrupted = set()
    while True:
        threads = {sid for sid, owner in turn.rpc.routes.items() if owner is route}
        route.completion.clear()
        if turn.rpc.reader.done():
            raise ConnectionError("App-server disconnected")
        if await _settle(turn, threads, interrupted):
            break
        with suppress(TimeoutError):
            await asyncio.wait_for(route.completion.wait(), CANCEL_POLL_SEC)
    for sid in threads:
        del turn.rpc.routes[sid]
    for tid, owner in tuple(turn.rpc.roots.items()):
        if owner is route:
            del turn.rpc.roots[tid]
    if turn.start_call:
        turn.start_call.cancel()
        await asyncio.gather(turn.start_call, return_exceptions=True)
