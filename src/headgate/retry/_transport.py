# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""The retry layer: the top of every client's transport stack, re-sending a request when it is safe and worthwhile.

For each request :class:`RetryTransport` runs a sequence of attempts under the call's policy (``RETRY_POLICY`` on its
:class:`~headgate._core.CallContext`, else the transport's own):

1. **Send.** Each attempt begins an attempt on the call's context, with its read, write, connect and pool timeouts cut
   to the time left before the call's deadline. With a :class:`~headgate.retry.Hedge`, an idempotent request that has
   not answered after ``hedge.after`` seconds is sent again beside the first, and the first answer wins.
2. **Classify** the result (:mod:`headgate.retry._classify`): an answer is returned; a failure is retryable or not.
   The verdict is put on the context (``RETRY_OUTCOME``) for the error the client raises, with the call's own: the
   call judged by its method, a key the caller gave it, and whether any of its attempts may have been processed. So the
   GET a 303 made of a POST is re-sent as a GET, and a POST the policy keyed under its own key, while the error either
   raises judges the POST as a later call of it would send it.
3. **Stop** with the last failure (re-raise the exception, or return the response for the client to raise) when it is
   not retryable, the attempts are spent, this request's body cannot be sent again (``REPLAYABLE_BODY``, unless it is
   in memory, as the empty body of a redirect's GET is), the ``Retry-After`` is past ``max_retry_after``, the wait
   would leave less than ``min_attempt_time`` before the deadline, the origin's breaker is refusing
   (``BREAKER_GATE``), or the retry budget is spent. Each stop that is not plain exhaustion adds a
   note: ``"the request body is a one-shot stream, so it is not sent again"``, ``"Retry-After 60.0s exceeds
   max_retry_after 30.0s"``, ``"deadline exhausted"``, ``"circuit opened"`` or ``"retry budget exhausted"``.
4. **Wait**: a ``Retry-After`` exactly, as classification read it, else the backoff for the retry's number (hedges
   are not counted); a failed response is first read (a bounded head of its body) and closed, so no connection is
   held through the wait. ``RetryScheduled`` is emitted for every retry and hedge. The deadline and the breaker are
   checked again after the wait, before the next attempt starts.

A retry or hedge spends the retry budget when it is scheduled, and gives it back when it is never sent: the breaker
opened or the deadline came during the wait, the rate budget could not admit it before the deadline
(``BudgetBacklogError``, ``BudgetPausedError``, after which the call ends with the failure it has), the call was
cancelled during the wait, or the send was cancelled before it reached the network transport (a hedge that lost while
queued in the rate budget). A send the rate budget refused is withdrawn from the call's attempts, with no history line.

A hedge is sent as a copy of the request (its own headers and extensions, and a copy of its in-memory body; a
streamed body is never hedged) on the same call context, so concurrent sends share the context's send progress. That
is sound because only idempotent methods are hedged, and their retry decisions never depend on send progress.

Every attempt adds a history line to the call's notes, which the client attaches to the error it raises, for example
``attempt 2/3: 503 Service Unavailable (Retry-After 2.0s) after 0.41s`` or ``attempt 1/3: ReadTimeout after 30.0s``.
Lines name statuses and exception types only, never a URL, header or message, so they carry no credential.
"""

import asyncio
import contextlib
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Final, override

import httpx2

from headgate._core import (
    BREAKER_GATE,
    SENDING,
    SYSTEM_TIMING,
    BudgetBacklogError,
    BudgetPausedError,
    CallContext,
    Clock,
    RandomSource,
    RetryScheduled,
    Sleep,
    Timing,
)
from headgate.retry._budget import RetryLedger
from headgate.retry._classify import Attempted, Verdict, classify, nothing_sent, untaken
from headgate.retry._policy import (
    NETWORK_ERRORS,
    PROCESSED,
    REPLAYABLE_BODY,
    RETRY_OUTCOME,
    RETRY_POLICY,
    RetryBudget,
    RetryOutcome,
    RetryShare,
    is_keyed,
    keyed_by_caller,
    ledger_of,
    repeatable,
    wait_after,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from headgate._core import SendProgress
    from headgate.retry._policy import Hedge, RetryPolicy

__all__ = ["RetryTransport"]

#: The most of a failed response's body kept through the wait, for the error raised if no later attempt answers.
_PARKED_BODY_BYTES: Final = 64 * 1024

#: Headers describing the on-the-wire encoding, dropped from a parked response because its body is already decoded.
_WIRE_ENCODING_HEADERS: Final = frozenset({"content-encoding", "content-length", "transfer-encoding"})

#: The reason a ``RetryScheduled`` event gives for a hedge.
_HEDGE_REASON: Final = "hedge"

#: What the rate budget raises for a send it cannot admit before the call's deadline: its turn, or the server's pause,
#: ends too late. Such a send never reached the network, so it is no attempt.
_UNSENT: Final = (BudgetBacklogError, BudgetPausedError)


@dataclass(frozen=True, slots=True)
class _Attempt:
    """One send's result: the response or the exception, what classification made of it, and the request sent.

    ``own`` is the call's verdict on it, as on the call's own request: whether sending the call again would be safe
    after this result alone, before what the call's other sends did.
    """

    result: httpx2.Response | Exception
    verdict: Verdict
    request: httpx2.Request
    own: bool

    @property
    def retryable_failure(self) -> bool:
        """Whether this attempt failed in a way another attempt may fix."""
        return self.verdict.failure and self.verdict.retryable


def _rounded(seconds: float) -> str:
    """Return *seconds* as a history line writes it: rounded to hundredths, with an ``s``."""
    return f"{round(seconds, 2)}s"


def _describe(result: httpx2.Response | Exception, verdict: Verdict) -> str:
    """Return what a history line says of an attempt's result: the status and phrase, or the exception type."""
    if isinstance(result, httpx2.Response):
        phrase = httpx2.codes.get_reason_phrase(result.status_code)
        text = f"{result.status_code} {phrase}".rstrip()
        if verdict.retry_after is not None:
            text += f" (Retry-After {_rounded(verdict.retry_after)})"
        return text
    name = type(result).__name__
    return name if verdict.reason == name else f"{name} ({verdict.reason})"


async def _close(response: httpx2.Response) -> None:
    """Close *response*, suppressing the error closing a partly read compressed stream may raise."""
    with contextlib.suppress(httpx2.HTTPError):
        await response.aclose()


async def _parked(response: httpx2.Response, request: httpx2.Request) -> httpx2.Response:
    """Read a bounded head of *response*'s body, close it, and return an in-memory copy holding no connection."""
    chunks: list[bytes] = []
    total = 0
    with contextlib.suppress(httpx2.HTTPError):
        async for chunk in response.aiter_bytes():
            chunks.append(chunk)
            total += len(chunk)
            if total >= _PARKED_BODY_BYTES:
                break
    await _close(response)
    return httpx2.Response(
        status_code=response.status_code,
        headers=[(k, v) for k, v in response.headers.multi_items() if k.lower() not in _WIRE_ENCODING_HEADERS],
        content=b"".join(chunks)[:_PARKED_BODY_BYTES],
        request=request,
        extensions=response.extensions,
    )


def _clone(request: httpx2.Request) -> httpx2.Request:
    """Return a copy of *request* for a hedge to send beside it: own headers, extensions and in-memory body."""
    return httpx2.Request(
        request.method,
        request.url,
        headers=request.headers.copy(),
        content=request.content,
        extensions=dict(request.extensions),
    )


@dataclass(frozen=True, slots=True)
class _Decision:
    """What follows a classified attempt: a retry after ``delay`` seconds, or a stop, explained by ``note`` if set."""

    delay: float | None = None
    note: str | None = None


#: The decision to stop without a note: an answer, a failure that is not retryable, or the attempts spent.
_STOP = _Decision()


@dataclass(frozen=True, slots=True)
class _Via:
    """How a sequence sends, waits and draws: the transport below the retry layer, and the injected sleep and random."""

    transport: httpx2.AsyncBaseTransport
    sleep: Sleep
    random: RandomSource
    wall_clock: Clock


class _Sequence:
    """One request's attempts under one policy: the state of a single :meth:`RetryTransport.handle_async_request`."""

    def __init__(
        self,
        request: httpx2.Request,
        context: CallContext,
        policy: RetryPolicy,
        *,
        via: _Via,
        budget: RetryLedger | None,
    ) -> None:
        """Prepare to send *request*, whose call is *context*, under *policy*, *via* the layer below.

        *budget* is the ledger of the retry budget the call spends, if the policy has one.
        """
        self._transport = via.transport
        self._sleep = via.sleep
        self._random = via.random
        self._wall_clock = via.wall_clock
        self._request = request
        self._context = context
        self._policy = policy
        self._timeout = request.extensions.get("timeout")
        self._method = request.method.upper()
        self._keyed = is_keyed(context, request)
        # Judged by this request's own body: the GET a 303 makes of a one-shot upload carries an empty one in memory.
        self._replayable = context.get(REPLAYABLE_BODY) is not False or isinstance(request.stream, httpx2.ByteStream)
        # The call as its error judges it: its own method, and a key only the caller gave it.
        self._call_method = context.info.method.upper()
        self._call_keyed = keyed_by_caller(context, request)
        self._repeatable = repeatable(context, request, policy)
        self._retry_budget = budget
        self._sent = 0
        self._retries = 0
        self._clones: list[httpx2.Request] = []

    # Attempts.

    def _fit_timeout(self, request: httpx2.Request) -> None:
        """Cut the request's own timeouts to the time left before the deadline, never below ``min_attempt_time``."""
        if self._timeout is not None:
            request.extensions["timeout"] = self._timeout
        self._context.fit_timeouts(request, floor=self._policy.min_attempt_time)

    def _attempted(self, progress: SendProgress) -> Attempted:
        """Return what classification needs to know about this request and one attempt's *progress*."""
        return Attempted(method=self._method, keyed=self._keyed, progress=progress)

    def _as_call(self, progress: SendProgress) -> Attempted:
        """Return the call's own request as its error judges it, with one attempt's *progress*."""
        return Attempted(method=self._call_method, keyed=self._call_keyed, progress=progress)

    def _safe(self) -> bool:
        """Return whether the call is safe to send again whatever its sends did: repeatable, or none was processed.

        A send that may have been processed (:data:`~headgate.retry._policy.PROCESSED`), on this hop or an earlier one,
        leaves the call safe only as it stands: one the policy's own key had re-sent, or the call's own request a 303
        answered, may have been, and a later call of a POST would repeat it under another key.
        """
        return self._repeatable or self._context.get(PROCESSED) is not True

    def _mark(self, result: httpx2.Response | Exception, *, own: bool) -> None:
        """Mark the call :data:`~headgate.retry._policy.PROCESSED` when *result* may follow a server taking the send.

        It does unless the call's *own* verdict says no server can have (nothing written, a 425, a refused stream), or
        the answer is one a server gives without taking the request (a 401, a 307 or 308: see ``untaken``).
        """
        if not (own or untaken(result)):
            self._context.put(PROCESSED, value=True)

    def _outcome(self, attempt: _Attempt) -> RetryOutcome:
        """Return what the client reads of *attempt*, the call's latest: the call's verdict on it, and a judge of more.

        The call stays retryable only while it is :func:`~headgate.retry._policy.repeatable` or no send of it may have
        been processed (:meth:`_safe`).
        """
        verdict, judge = attempt.verdict, self._judge(self._context.progress)
        retryable = attempt.own and self._safe()
        return RetryOutcome(retryable, verdict.retry_after, judge, failure=verdict.failure, resends=verdict.retryable)

    def _judge(self, progress: SendProgress) -> Callable[[httpx2.Response | Exception], RetryOutcome]:
        """Return the verdicts :meth:`_outcome` gives, on another result of the attempt with *progress*.

        The judge holds the attempt's progress, not the context: it rides on the context (``RETRY_OUTCOME``), and one
        holding the context back would leave every call's objects in a reference cycle, for the garbage collector.
        """
        attempted, as_call = self._attempted(progress), self._as_call(progress)
        policy, wall_clock, safe = self._policy, self._wall_clock, self._safe()

        def judge(result: httpx2.Response | Exception) -> RetryOutcome:
            now = wall_clock()
            verdict = classify(result, attempted, policy, now=now)
            retryable = safe and classify(result, as_call, policy, now=now).retryable
            return RetryOutcome(retryable, verdict.retry_after, failure=verdict.failure, resends=verdict.retryable)

        return judge

    async def _send(self, request: httpx2.Request, *, hedge: bool = False, paid: bool = False) -> _Attempt:
        """Send *request* once, as a new attempt, and return its classified result with its history line added.

        *paid* says the send spent the retry budget (a retry, or a hedge), which a send never made gives back.
        """
        context = self._context
        begun = context.begin_attempt()
        progress = context.progress
        self._sent += 1
        number = self._sent
        self._fit_timeout(request)
        started = context.clock()
        prefix = f"attempt {number}/{self._policy.attempts}{' (hedge)' if hedge else ''}"
        result: httpx2.Response | Exception
        # Names this send's attempt to the layers below, which a hedge begun meanwhile would otherwise take as theirs.
        sending = SENDING.set((context, progress, begun))
        try:
            result = await self._transport.handle_async_request(request)
        except NETWORK_ERRORS as exc:
            result = exc
        except _UNSENT:
            # Never sent, so it is no attempt and spends no retry; the caller decides what the call ends with.
            context.withdraw_attempt()
            self._sent -= 1
            if paid:
                self._refund()
            raise
        except asyncio.CancelledError:
            # A losing hedge, or the whole call reaching its deadline: the history still accounts for the send. One
            # cancelled while queued in the rate budget never reached the network, so it gives back what it paid.
            if not nothing_sent(progress, None):
                context.mark_sent()
                context.put(PROCESSED, value=True)
            context.add_note(f"{prefix}: cancelled after {_rounded(context.clock() - started)}")
            if paid and not progress.dispatched:
                self._refund()
            raise
        finally:
            SENDING.reset(sending)
        if not nothing_sent(progress, result):
            context.mark_sent()
        now = self._wall_clock()
        verdict = classify(result, self._attempted(progress), self._policy, now=now)
        own = classify(result, self._as_call(progress), self._policy, now=now).retryable
        self._mark(result, own=own)
        context.add_note(f"{prefix}: {_describe(result, verdict)} after {_rounded(context.clock() - started)}")
        return _Attempt(result, verdict, request, own)

    async def _round(self, *, paid: bool = False) -> _Attempt:
        """Run one attempt: hedged when a hedge is configured and the request is idempotent with an in-memory body.

        A streamed body is never hedged, replayable or not: two sends would read one file or factory at once.
        *paid* says the attempt is a retry, which spent the retry budget before it was scheduled.
        """
        hedge = self._policy.hedge
        in_memory = isinstance(self._request.stream, httpx2.ByteStream)
        if hedge is None or self._method not in self._policy.methods or not in_memory:
            return await self._send(self._request, paid=paid)
        return await self._hedged(hedge, paid=paid)

    async def _hedged(self, hedge: Hedge, *, paid: bool) -> _Attempt:
        """Send the request, adding a hedge each time ``hedge.after`` passes unanswered; return the first answer.

        A retryable failure from one send leaves the others running, parked meanwhile (see :func:`_parked`) so it holds
        no connection or rate-budget slot another send waits for; once every send has failed, the last failure is
        returned to the retry loop. A hedge is admitted only when no answer is in hand, and starts at once, so a send
        cancelled before it reached the network is one its own handler sees. Every send that is not returned is
        cancelled, and its response closed.
        """
        sends = [asyncio.create_task(self._send(self._request, paid=paid), eager_start=True)]
        pending = set(sends)
        timer: asyncio.Task[None] | None = None
        extra = 0
        failed: _Attempt | None = None
        keep: _Attempt | None = None
        try:
            while True:
                # Whether an attempt is left is judged when the timer fires (see _admit_hedge).
                if timer is None and extra < hedge.max_extra:
                    timer = asyncio.create_task(_waited(self._sleep, hedge.after))
                waiting: set[asyncio.Task[_Attempt] | asyncio.Task[None]] = {*pending}
                if timer is not None:
                    waiting.add(timer)
                done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                kept = failed
                finished = [send for send in sends if send in done]
                answer, failed = await _first_answer(finished, pending=pending, failed=failed)
                if answer is not None:
                    keep = answer
                    return answer
                if timer in done:
                    timer = None
                    if self._admit_hedge(hedge.after):
                        extra += 1
                        clone = _clone(self._request)
                        self._clones.append(clone)
                        hedged = self._send(clone, hedge=True, paid=True)
                        task = asyncio.create_task(hedged, eager_start=True)
                        sends.append(task)
                        pending.add(task)
                    else:
                        extra = hedge.max_extra
                if not pending and failed is not None:
                    keep = failed
                    return failed
                if failed is not kept and failed is not None:
                    failed = await _parked_attempt(failed)
        finally:
            losers: list[asyncio.Task[_Attempt] | asyncio.Task[None]] = [*sends]
            if timer is not None:
                losers.append(timer)
            await _cancel_losers(losers, keep=keep)

    def _admit_hedge(self, after: float) -> bool:
        """Return whether a hedge may start now (an attempt left, time left, breaker closed, budget).

        Emits ``RetryScheduled`` when it may. The attempts are counted here, when the timer fires, rather than when it
        starts, so every send begun meanwhile counts.
        """
        if self._sent >= self._policy.attempts or self._stop_reason() is not None:
            return False
        if self._retry_budget is not None and not self._retry_budget.try_spend():
            return False
        self._scheduled(after, _HEDGE_REASON)
        return True

    # Decisions.

    def _stop_reason(self) -> str | None:
        """Return why no further attempt may start now (the deadline or the breaker), or ``None``."""
        remaining = self._context.remaining()
        if remaining is not None and remaining < self._policy.min_attempt_time:
            return "deadline exhausted"
        gate = self._context.get(BREAKER_GATE)
        if gate is not None and gate():
            return "circuit opened"
        return None

    def _decide(self, attempt: _Attempt) -> _Decision:
        """Return what follows *attempt*: the wait before retrying it, or a stop with the reason it is noted for."""
        if not attempt.retryable_failure or self._sent >= self._policy.attempts:
            return _STOP
        if (note := self._unsendable(attempt)) is not None:
            return _Decision(note=note)
        # The backoff grows with the retries made, not with the sends: a hedge is no retry.
        asked = attempt.verdict.retry_after
        # Draw only for a backoff, so a seeded source replays the same waits whatever the server asks.
        delay = wait_after(self._policy, asked, self._retries + 1, 1.0 if asked is not None else self._random())
        if (note := self._unaffordable(delay)) is not None:
            return _Decision(note=note)
        return _Decision(delay=delay)

    def _unsendable(self, attempt: _Attempt) -> str | None:
        """Return why the request may not be sent again at any time: its body, or a ``Retry-After`` past the cap."""
        if not self._replayable:
            return "the request body is a one-shot stream, so it is not sent again"
        asked = attempt.verdict.retry_after
        if asked is not None and asked > self._policy.max_retry_after:
            return f"Retry-After {_rounded(asked)} exceeds max_retry_after {_rounded(self._policy.max_retry_after)}"
        return None

    def _unaffordable(self, delay: float) -> str | None:
        """Return why a retry after *delay* seconds may not be scheduled: the deadline, the breaker, the budget."""
        remaining = self._context.remaining()
        if remaining is not None and remaining - delay < self._policy.min_attempt_time:
            return "deadline exhausted"
        if (reason := self._stop_reason()) is not None:
            return reason
        if self._retry_budget is not None and not self._retry_budget.try_spend():
            return "retry budget exhausted"
        return None

    def _refund(self) -> None:
        """Give back the retry budget a retry or hedge spent and then never sent."""
        if self._retry_budget is not None:
            self._retry_budget.refund()

    def _scheduled(self, delay: float, reason: str) -> None:
        """Emit ``RetryScheduled`` for the attempt about to be scheduled, when anyone is listening."""
        context = self._context
        if context.observed:
            context.emit(RetryScheduled(call=context.info, attempt=context.attempt + 1, delay=delay, reason=reason))

    # The sequence.

    async def run(self) -> httpx2.Response:
        """Send until an answer, or a failure the policy does not retry; return the response or raise the exception."""
        if self._retry_budget is not None:
            self._retry_budget.record_first()
        try:
            attempt = await self._round()
            while True:
                verdict = attempt.verdict
                self._context.put(RETRY_OUTCOME, self._outcome(attempt))
                decision = self._decide(attempt)
                if decision.delay is None:
                    if decision.note is not None:
                        self._context.add_note(decision.note)
                    return _settle(attempt)
                self._scheduled(decision.delay, verdict.reason)
                self._retries += 1
                try:
                    attempt = await _parked_attempt(attempt)
                    await self._sleep(decision.delay)
                except asyncio.CancelledError:
                    # The call ended during the wait, so the retry it paid for is never sent.
                    self._refund()
                    raise
                if (reason := self._stop_reason()) is not None:
                    self._refund()
                    self._context.add_note(reason)
                    return _settle(attempt)
                try:
                    retried = await self._round(paid=True)
                except _UNSENT:
                    # The rate budget could not send the retry before the deadline: the call ends with the failure it
                    # has, and the retry, never sent, has given its budget back.
                    self._context.add_note("deadline exhausted")
                    return _settle(attempt)
                await _release(attempt)
                attempt = retried
        finally:
            if self._timeout is not None:
                # A stream's later reads go by the call's own timeout once its head has arrived, a hedge's too.
                for request in (self._request, *self._clones):
                    request.extensions["timeout"] = self._timeout


async def _first_answer(
    finished: list[asyncio.Task[_Attempt]], *, pending: set[asyncio.Task[_Attempt]], failed: _Attempt | None
) -> tuple[_Attempt | None, _Attempt | None]:
    """Take the *finished* sends out of *pending*; return the first answer among them, and the last failure so far.

    An answer is an attempt that is not a retryable failure. A failure a later one replaces is closed. A send the rate
    budget could not admit before the deadline was never sent, so it is passed over while another send is still running
    or one has failed; otherwise its ``BudgetBacklogError`` or ``BudgetPausedError`` is raised.
    """
    for task in finished:
        pending.discard(task)
        if (pending or failed is not None) and isinstance(task.exception(), _UNSENT):
            continue
        attempt = task.result()
        if not attempt.retryable_failure:
            return attempt, failed
        if failed is not None:
            await _release(failed)
        failed = attempt
    return None, failed


async def _waited(sleep: Sleep, seconds: float) -> None:
    """Wait *seconds* through *sleep*, as a coroutine a task can run."""
    await sleep(seconds)


def _settle(attempt: _Attempt) -> httpx2.Response:
    """Return *attempt*'s response, or raise its exception."""
    if isinstance(attempt.result, Exception):
        raise attempt.result
    return attempt.result


async def _release(attempt: _Attempt) -> None:
    """Close *attempt*'s response, if it has one: it is not the one returned."""
    if isinstance(attempt.result, httpx2.Response):
        await _close(attempt.result)


async def _parked_attempt(attempt: _Attempt) -> _Attempt:
    """Return *attempt* with its response, if any, parked in memory (see :func:`_parked`) for the wait."""
    if not isinstance(attempt.result, httpx2.Response):
        return attempt
    return replace(attempt, result=await _parked(attempt.result, attempt.request))


async def _cancel_losers(tasks: list[asyncio.Task[_Attempt] | asyncio.Task[None]], *, keep: _Attempt | None) -> None:
    """Cancel every task still running, wait for them all, and close every attempt's response but *keep*'s."""
    for task in tasks:
        task.cancel()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for result in results:
        if isinstance(result, _Attempt) and result is not keep:
            await _release(result)


class RetryTransport(httpx2.AsyncBaseTransport):
    """Re-send a request when its policy says it is safe and worthwhile, and close what it wraps.

    See the module docstring for the sequence it runs. A policy's :class:`~headgate.retry.RetryShare` is spent from a
    ledger this transport keeps, one per distinct share, shared by every call through it (one client and its views and
    routes); a policy's own :class:`~headgate.retry.RetryBudget` is spent through its ledger, shared with whoever else
    holds it.
    """

    def __init__(
        self,
        *,
        transport: httpx2.AsyncBaseTransport,
        policy: RetryPolicy,
        timing: Timing = SYSTEM_TIMING,
    ) -> None:
        """Re-send through *transport* under *policy*; *timing* waits, draws the jitter and runs a budget's window."""
        self._transport = transport
        self._via = _Via(transport, timing.sleep, timing.random, timing.wall_clock)
        self.policy = policy
        self._timing = timing
        self._budgets: dict[RetryShare, RetryLedger] = {}

    def _budget(self, budget: RetryShare | RetryBudget | None) -> RetryLedger | None:
        """Return the ledger a policy's *budget* spends: a shared budget's, this client's for a share; or none."""
        if budget is None:
            return None
        if isinstance(budget, RetryBudget):
            return ledger_of(budget)
        own = self._budgets.get(budget)
        if own is None:
            own = self._budgets[budget] = RetryLedger(budget, self._timing.clock)
        return own

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        # httpx2 builds a redirect hop over the last hop's body unread; read one in memory, so a hedge copies it and a
        # middleware reads request.content on every hop.
        if isinstance(request.stream, httpx2.ByteStream):
            await request.aread()
        context = CallContext.of(request)
        policy = context.get(RETRY_POLICY) or self.policy
        sequence = _Sequence(request, context, policy, via=self._via, budget=self._budget(policy.budget))
        return await sequence.run()

    @override
    async def aclose(self) -> None:
        """Close the wrapped transport (``httpx2.AsyncBaseTransport.aclose`` is a no-op)."""
        await self._transport.aclose()
