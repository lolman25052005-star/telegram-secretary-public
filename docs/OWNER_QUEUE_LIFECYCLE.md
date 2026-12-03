# Owner task lifecycle

An admitted `/ask` has a durable identity before its asynchronous worker starts.
If creating that worker fails, the request must remain consumed: a later message
must not silently execute the abandoned request along with the new task.

The queue assigns its first FIFO job before creating a worker. A small startup
reservation still counts toward the existing waiting limit until the coroutine
starts. Its completion callback releases that reservation and balances the queue
even when cancellation happens before the coroutine's first step. A successfully
started worker continues to drain FIFO jobs as before; there is no new task per
ordinary queued job, timer, retry loop or resume mechanism.

Creation failure closes the unstarted coroutine and records the existing compatible
`storage_failed` terminal code for that assigned request. Here that code means the
work could not start; it does not diagnose a database failure. The bounded scheduler
then considers each remaining accepted job at most once in that pass. A persistent
factory failure produces a separate terminal result for each assigned job. It
never clears other jobs without accounting for them or restarts an active worker.
`accepted` denotes durable admission, not successful completion.

Cancellation after execution starts records `cancelled` and retains the worker
slot until the coroutine actually finishes. Ordinary application shutdown retains
its prior behavior: reject submissions, cancel waiting work and drain existing paid
work before returning. Cooperative callbacks are still required; this change does
not guarantee a wall-clock shutdown bound for a callback that suppresses cancellation.

The default remains one active worker and two waiting jobs. Input/context/output
limits, model selection, owner checks, durable reserve/start/route identities,
provider calls and delivery behavior are unchanged. No database schema, ledger
method, environment setting, document handler or Telegram registration changes.
If recording a terminal result fails or is uncertain, the original reservation
still prevents the same command from being accepted again, including after restart.

Offline lifecycle regressions use real temporary SQLite and fake async work. They
cover creation failure, cancellation before startup, later fresh requests, restart
deduplication, other active/queued jobs, persistent/transient factory failure and
shutdown. These checks are not a live Telegram/provider or production load test.
