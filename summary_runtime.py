"""One tracked summary per application; no queue, retry or provider work."""
import asyncio


class SummaryRuntime:
    def __init__(self, sender):
        self.sender = sender
        self.task = None
        self.active = False
        self.closing = False

    def submit(self, context, *, expected_owner):
        # The caller authenticates the trigger before admission; the existing
        # sender rechecks this exact owner before lookup, every send and marking.
        if self.closing:
            return "closing"
        if type(expected_owner) is not int or not 0 < expected_owner < 2**63:
            return "unauthorized"
        if self.active:
            return "busy"
        self.active = True
        coroutine = self._run(context, expected_owner)
        try:
            task = asyncio.create_task(coroutine, name="secretary-summary")
        except BaseException as error:
            coroutine.close()
            self.active = False
            if not isinstance(error, Exception):
                raise
            print("Summary task could not start; no automatic retry.")
            return "unavailable"
        self.task = task
        task.add_done_callback(self._finished)
        return "accepted"

    async def _run(self, context, expected_owner):
        try:
            await self.sender(context, expected_owner=expected_owner,
                              owner_guard=lambda: not self.closing)
        except Exception:
            # SDK exceptions can contain text, credentials or Telegram URLs.
            print("Summary outcome unconfirmed; no automatic retry.")

    def _finished(self, done):
        if self.task is done:
            self.task = None
            self.active = False
        try:
            done.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            print("Summary completion unconfirmed; no automatic retry.")

    async def close(self):
        self.closing = True
        task = self.task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
