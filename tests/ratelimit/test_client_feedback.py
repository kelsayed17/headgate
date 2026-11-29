# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Server rate-limit feedback through ``Client``: a pause every sharer honors, or raises past a deadline.

The budgets here run on a fake clock and sleep, so a pause of minutes costs nothing; the module keeps the real
``RateBudget.wait`` (``call_policy``), which is where the pause is enforced.
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING

import httpx2
import pytest

from headgate import (
    CallPolicy,
    Client,
    ClientError,
    ClientTimeoutError,
    HttpCache,
    HttpOptions,
    Json,
    Rate,
    RateBudget,
    RateLimitError,
)
from headgate._core import AttemptFinished, CallFinished, RateLimited, Timing
from headgate.events import CacheChecked, CacheOutcome
from headgate.testing import FakeTransport, TestClock
from tests.support.breakers import failures
from tests.support.events import Recorder
from tests.support.responses import RESPONSE
from tests.support.timing import built_on

if TYPE_CHECKING:
    from hishel import AsyncSqliteStorage

pytestmark = pytest.mark.call_policy

_HOST = "limited.example"

#: The pause the server asks for, and a call deadline shorter than it.
_PAUSE = 30
_DEADLINE = 1.0


class _Server:
    """Refuse the first request with a 429 asking for :data:`_PAUSE` seconds, then answer 200; count the requests."""

    def __init__(self) -> None:
        """Start with nothing received."""
        self.received = 0

    def __call__(self, _request: httpx2.Request) -> httpx2.Response:
        """Answer the request."""
        self.received += 1
        if self.received == 1:
            return httpx2.Response(429, headers={"Retry-After": str(_PAUSE)})
        return httpx2.Response(200, content=b"{}")


#: The timing each budget :func:`_budget` built runs on, which the clients sharing it are built on too.
_TIMINGS: dict[RateBudget, Timing] = {}


def _budget(clock: TestClock) -> RateBudget:
    """Return a generous budget on *clock*."""
    timing = Timing(clock=clock, sleep=clock.sleep, wall_clock=clock)
    budget = built_on(timing, lambda: RateBudget(Rate.per_second(100)))
    _TIMINGS[budget] = timing
    return budget


def _client(
    budget: RateBudget, server: _Server, *, cache: HttpCache | None = None, recorder: Recorder | None = None
) -> Client:
    """Return a client spending *budget* against *server*, sending each call once, on the budget's timing."""
    return built_on(
        _TIMINGS[budget],
        lambda: Client(
            base_url=f"https://{_HOST}",
            policy=CallPolicy(rate=budget, retry=None, cache=cache),
            http=HttpOptions(transport=httpx2.MockTransport(server)),
            observers=() if recorder is None else (recorder,),
        ),
    )


async def test_a_429_pauses_the_budget_for_every_client_sharing_it() -> None:
    """Make a second client sharing the budget wait out the first client's 429 before it sends."""
    clock = TestClock()
    budget = _budget(clock)
    server = _Server()
    recorder = Recorder()
    with pytest.raises(RateLimitError):
        await _client(budget, server).get("x", expect=RESPONSE)

    response = await _client(budget, server, recorder=recorder).get("x", expect=RESPONSE)

    assert response.status_code == httpx2.codes.OK
    assert clock.sleeps == [_PAUSE]
    waits = [event for event in recorder.events if isinstance(event, RateLimited)]
    assert [(event.delay, event.reason) for event in waits] == [(_PAUSE, "paused")]


async def test_a_pause_past_the_deadline_raises_rate_limit_error_without_sending() -> None:
    """Raise ``RateLimitError`` at once, retryable and carrying the pause, when the call cannot outwait it."""
    clock = TestClock()
    budget = _budget(clock)
    server = _Server()
    client = _client(budget, server)
    with pytest.raises(RateLimitError) as refused:
        await client.get("x", expect=RESPONSE)

    with pytest.raises(RateLimitError) as raised:
        await client.get("x", expect=RESPONSE, deadline=_DEADLINE)

    assert refused.value.status_code == httpx2.codes.TOO_MANY_REQUESTS, "the 429 the wire sent for that call"
    error = raised.value
    assert (error.status_code, error.retryable, error.retry_after, error.sent) == (None, True, _PAUSE, False)
    assert (error.attempts, getattr(error, "__notes__", [])) == (0, []), "an attempt never sent is no attempt"
    assert str(error).endswith("past the call's deadline"), "no status tag: this call got no status"
    assert server.received == 1, "the refused call never reached the server"
    assert failures(client, _HOST) == 0, "neither the 429 nor the local refusal is a host failure"


async def test_a_call_the_paused_budget_refuses_reports_no_attempt() -> None:
    """Emit no ``AttemptFinished`` for a send the budget refused before it reached the network."""
    clock = TestClock()
    budget = _budget(clock)
    server = _Server()
    recorder = Recorder()
    with pytest.raises(RateLimitError):
        await _client(budget, server).get("x", expect=RESPONSE)

    with pytest.raises(RateLimitError):
        await _client(budget, server, recorder=recorder).get("x", expect=RESPONSE, deadline=_DEADLINE)

    assert not [event for event in recorder.events if isinstance(event, AttemptFinished)]
    finished = [event for event in recorder.events if isinstance(event, CallFinished)]
    assert [(event.attempts, event.error) for event in finished] == [(0, "RateLimitError")]


async def test_a_pause_past_the_deadline_is_not_mistaken_for_a_cache_fault(storage: AsyncSqliteStorage) -> None:
    """Raise the pause through the cache layer as itself, reporting no cache degradation."""
    clock = TestClock()
    budget = _budget(clock)
    server = _Server()
    cache = HttpCache(storage=storage, ttl=None)
    recorder = Recorder()
    client = _client(budget, server, cache=cache, recorder=recorder)
    with pytest.raises(RateLimitError):
        await client.get("x", expect=RESPONSE)

    with pytest.raises(RateLimitError, match="past the call's deadline"):
        await client.get("x", expect=RESPONSE, deadline=_DEADLINE)

    assert CacheOutcome.DEGRADED not in [event.outcome for event in recorder.of(CacheChecked)]


async def test_feedback_from_another_origin_neither_pauses_nor_throttles_the_shared_budget() -> None:
    """Pace a call to another origin, but heed only the client's own origin's 429: the budget is shared by origin."""
    clock = TestClock()
    budget = _budget(clock)
    client = _client(budget, _Server())
    with pytest.raises(RateLimitError):
        await client.get(httpx2.URL("https://elsewhere.example/x"), expect=RESPONSE)
    assert (budget.pause_remaining, budget.effective_rate) == (0.0, budget.rate)

    own = _client(budget, _Server())
    with pytest.raises(RateLimitError):
        await own.get("x", expect=RESPONSE)
    assert budget.pause_remaining == _PAUSE


#: A response that names the quota spent for two minutes, as a redirect may.
_SPENT = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "120"}


@dataclasses.dataclass(frozen=True)
class _Redirected:
    """A call a redirect answers: its *method*, the redirect's *status*, and whether the call is safe to send again."""

    method: str
    status: int
    retryable: bool

    async def call(self, client: Client) -> object:
        """Make the call through *client*."""
        if self.method == "POST":
            return await client.post("orders", expect=RESPONSE, body=Json({"qty": 1}))
        return await client.get("orders", expect=RESPONSE)


@dataclasses.dataclass(frozen=True)
class _Refusal:
    """How the budget refuses the redirect's hop: the *rate* it paces at, the redirect's *headers*, the error."""

    rate: Rate | None
    headers: dict[str, str]
    kind: type[ClientError]


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(_Redirected("POST", 303, retryable=False), id="POST-303"),
        pytest.param(_Redirected("POST", 307, retryable=True), id="POST-307"),
        pytest.param(_Redirected("GET", 302, retryable=True), id="GET-302"),
    ],
)
@pytest.mark.parametrize(
    "refusal",
    [
        pytest.param(_Refusal(Rate.per_minute(1), {}, ClientTimeoutError), id="turn-past-the-deadline"),
        pytest.param(_Refusal(None, _SPENT, RateLimitError), id="paused-past-the-deadline"),
    ],
)
async def test_a_redirect_the_budget_cannot_send_in_time_is_judged_as_the_call(
    call: _Redirected, refusal: _Refusal
) -> None:
    """Judge a redirect's hop the rate budget refused as the call it follows, which was sent and answered.

    A POST a 303 answered may have been processed, so it is not retryable without a key the caller gave it; one a 307
    asked for elsewhere was taken by no server, so it is; a GET is. Neither error says the call was never sent.
    """
    moved = httpx2.Response(call.status, headers={"Location": "/orders/1", **refusal.headers})
    fake = FakeTransport().reply(call.method, "/orders", moved).reply("GET", "/orders/1", 200)
    with TestClock().install():
        client = Client(
            base_url=f"https://{_HOST}",
            policy=CallPolicy(rate=refusal.rate, deadline=10.0),
            http=HttpOptions(transport=fake),
        )

    with pytest.raises(refusal.kind) as raised:
        await call.call(client)

    assert (raised.value.sent, raised.value.retryable) == (True, call.retryable)
    assert "never sent" not in str(raised.value)
    assert len(fake.calls) == 1


async def test_a_redirect_whose_budget_turn_is_past_the_deadline_names_the_attempt_it_did_not_send() -> None:
    """Say which attempt the budget did not send: the redirect's, after the call's own request was answered."""
    moved = httpx2.Response(httpx2.codes.SEE_OTHER, headers={"Location": "/orders/1"})
    fake = FakeTransport().reply("POST", "/orders", moved)
    with TestClock().install():
        client = Client(
            base_url=f"https://{_HOST}",
            policy=CallPolicy(rate=Rate.per_minute(1), deadline=10.0),
            http=HttpOptions(transport=fake),
        )

    with pytest.raises(ClientTimeoutError) as raised:
        await client.post("orders", expect=RESPONSE, body=Json({"qty": 1}))

    assert str(raised.value) == (
        f"[{_HOST}] POST orders: the rate budget's turn in 60s comes after the call's deadline, before attempt 2 was "
        "sent"
    )
    assert raised.value.attempts == 1
