"""Share a local SQL process only after both data.query actions have been authorized."""

import asyncio


class QueryPair:
    """Owned by two calls from one execution. Never shared between turns or leases."""

    def __init__(self):
        self._first = None
        self._closed = False
        self.serial = asyncio.Lock()

    def close(self):
        # A denied, cached or cancelled peer may never reach the SQL worker.
        self._closed = True
        if self._first is not None and not self._first[1].done():
            self._first[1].set_result(None)

    async def submit(self, request, dispatch):
        if self._closed:
            return None
        if self._first is None:
            future = asyncio.get_running_loop().create_future()
            self._first = (request, future)
            return await future

        first, future = self._first
        if future.done() or (first | {"statements": request["statements"]}) != request:
            self.close()
            return None
        self._first = None
        self._closed = True
        statements = first["statements"] + request["statements"]
        try:
            left, right = await dispatch(request | {"statements": statements, "parallel": True})
        except (Exception, asyncio.CancelledError) as exc:
            if not future.done():
                future.set_exception(exc)
            raise
        if not future.done():
            future.set_result(left)
        return right
