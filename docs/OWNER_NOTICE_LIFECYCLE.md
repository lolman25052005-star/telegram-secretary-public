# Owner notice scheduling failure

Private owner notices are best effort, with at most two unfinished notice tasks.
If task creation fails, the unstarted send coroutine is now closed and the
ordinary scheduling exception returns quietly. It cannot escape an `/ask`
fallback and cause another failed fallback notice. A control `BaseException`
still propagates after the same coroutine cleanup.

Failure creates no tracked task, send, replay or retry. Existing notice tasks
remain in place, and a later fresh notice can use the available capacity.
Cancellation before the task's first step still uses the existing task completion
callback to remove it from the tracked set. The registered owner, shutdown gate,
ten-second send timeout, fixed notice text and no-retry delivery behavior are
unchanged. An already started remote send cannot be recalled with certainty.

The separate owner task queue lifecycle change handles failed creation of an AI
worker. This notice change only closes the notification coroutine; it does not
modify owner task admission, attempt records, model policy, context, provider
calls or Telegram handler registration.

Synthetic checks exercise the actual registered `/ask` callback and temporary
SQLite, including a global task-creation failure with the separately reviewed
queue fix. They do not establish live Telegram delivery or deployment.
