# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""A one-shot ``content=`` stream is sent once, and a factory's body whole on every send.

The client marks a one-shot body with ``REPLAYABLE_BODY``; the retry layer and the redirect hooks honor the mark.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

import httpx2
import pytest

from headgate import Expect, Raw, Reader, UpstreamStatusError, nothing
from headgate.testing import FakeTransport
from tests.integration._support import client

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

#: The methods a stream with a body is opened with: a GET or HEAD takes none.
type _WithBody = Literal["POST", "PUT", "PATCH", "DELETE", "QUERY"]

_CHUNKS = (b"first,", b"second,", b"third")
_BODY = b"".join(_CHUNKS)


async def _chunks() -> AsyncIterator[bytes]:
    """Yield the body in pieces, as a one-shot stream does."""
    for chunk in _CHUNKS:
        yield chunk


@pytest.mark.parametrize("method", ["POST", "PUT"])
async def test_a_one_shot_body_answered_503_is_not_sent_again(method: _WithBody) -> None:
    """Send a one-shot stream once, though the 503 is retryable, and raise it rather than ``StreamConsumed``."""
    fake = FakeTransport().reply(method, "/v1/upload", 503, 200)
    built = client(fake)

    with pytest.raises(UpstreamStatusError) as raised:
        async with built.stream("upload", method=method, body=Raw(_chunks()), idempotency_key="k"):
            pass

    assert raised.value.status_code == httpx2.codes.SERVICE_UNAVAILABLE
    assert [request.content for request in fake.calls] == [_BODY]
    assert "the request body is a one-shot stream, so it is not sent again" in raised.value.__notes__


@pytest.mark.parametrize("method", ["POST", "PUT"])
async def test_a_factory_body_is_sent_whole_on_every_attempt(method: _WithBody) -> None:
    """Build the body afresh for each send, so a retried POST or PUT sends all of it again."""
    fake = FakeTransport().reply(method, "/v1/upload", 503, 200)
    built = client(fake)

    async with built.stream("upload", method=method, body=Raw(_chunks), idempotency_key="k") as stream:
        assert stream.status_code == httpx2.codes.OK

    assert [request.content for request in fake.calls] == [_BODY, _BODY]


@pytest.mark.parametrize(
    ("status", "method"), [(307, "POST"), (308, "POST"), (301, "PUT"), (302, "QUERY"), (307, "QUERY")]
)
async def test_a_redirect_asking_for_a_one_shot_body_again_is_not_followed(status: int, method: _WithBody) -> None:
    """Return the redirect as the final answer, with a note, instead of failing in httpx2 with ``StreamConsumed``.

    A QUERY keeps its method on a 301 or 302, as a PUT does, so it sends its body again; a GET or HEAD takes no body.
    """
    moved = httpx2.Response(status, headers={"Location": "/v1/elsewhere"})
    fake = FakeTransport().reply(method, "/v1/upload", moved).reply(method, "/v1/elsewhere", 200)
    built = client(fake)

    with pytest.raises(UpstreamStatusError) as raised:
        async with built.stream("upload", method=method, body=Raw(_chunks())):
            pytest.fail("the block runs only for a 2xx")

    assert raised.value.status_code == status
    assert len(fake.calls) == 1
    assert raised.value.__notes__[-1] == (
        f"did not follow the {status} redirect: it asks for the request body again, and the body was a one-shot stream "
        "(give Raw a factory to make it replayable)"
    )


async def test_a_call_not_following_redirects_keeps_the_location_of_a_one_shot_bodys_307() -> None:
    """Leave a 307 a call does not follow as it came, ``Location`` and all, with no note: nothing was refused."""
    moved = httpx2.Response(httpx2.codes.TEMPORARY_REDIRECT, headers={"Location": "/v1/elsewhere"})
    fake = FakeTransport().reply("POST", "/v1/upload", moved)
    built = client(fake)

    location = await built.post(
        "upload",
        expect=Expect(nothing).on(httpx2.codes.TEMPORARY_REDIRECT, _location),
        body=Raw(_chunks()),
        follow_redirects=False,
    )

    assert location == "/v1/elsewhere"


@Reader
def _location(response: httpx2.Response, /) -> str | None:
    """Return *response*'s ``Location``, if it kept one."""
    return response.headers.get("Location")


async def test_a_declared_redirect_answer_reads_the_unfollowed_hop() -> None:
    """Hand a call that declares the 307 its response, ``Location`` removed, since it was not followed."""
    moved = httpx2.Response(httpx2.codes.TEMPORARY_REDIRECT, headers={"Location": "/v1/elsewhere"})
    fake = FakeTransport().reply("POST", "/v1/upload", moved)
    built = client(fake)

    status = await built.post(
        "upload", expect=Expect(nothing).on(httpx2.codes.TEMPORARY_REDIRECT, _status), body=Raw(_chunks())
    )

    assert status == httpx2.codes.TEMPORARY_REDIRECT


@Reader
def _status(response: httpx2.Response, /) -> int:
    """Return *response*'s status."""
    return response.status_code


@pytest.mark.parametrize(
    ("status", "method"),
    [(303, "PUT"), (302, "POST"), (302, "PUT"), (302, "PATCH"), (302, "DELETE"), (301, "POST")],
)
async def test_a_redirect_that_drops_the_body_is_followed(status: int, method: _WithBody) -> None:
    """Follow a redirect httpx2 turns into a body-less GET, since nothing is sent twice."""
    moved = httpx2.Response(status, headers={"Location": "/v1/done"})
    fake = FakeTransport().reply(method, "/v1/upload", moved).reply("GET", "/v1/done", 200)
    built = client(fake)

    async with built.stream("upload", method=method, body=Raw(_chunks())) as stream:
        assert stream.status_code == httpx2.codes.OK

    assert [request.method for request in fake.calls] == [method, "GET"]


async def test_a_factory_body_follows_a_307() -> None:
    """Follow a 307 with a factory body, sending the whole body to the new location."""
    moved = httpx2.Response(httpx2.codes.TEMPORARY_REDIRECT, headers={"Location": "/v1/elsewhere"})
    fake = FakeTransport().reply("POST", "/v1/upload", moved).reply("POST", "/v1/elsewhere", 200)
    built = client(fake)

    await built.post("upload", expect=nothing, body=Raw(_chunks))

    assert [request.content for request in fake.calls] == [_BODY, _BODY]


async def test_the_get_a_303_makes_of_a_one_shot_upload_is_retried_as_any_get() -> None:
    """Re-send the GET a 303 answers a one-shot upload with: it carries none of the body, so nothing is sent twice."""
    moved = httpx2.Response(httpx2.codes.SEE_OTHER, headers={"Location": "/v1/done"})
    fake = FakeTransport().reply("POST", "/v1/upload", moved).reply("GET", "/v1/done", 503, 200)
    built = client(fake)

    await built.post("upload", expect=nothing, body=Raw(_chunks()))

    assert [request.method for request in fake.calls] == ["POST", "GET", "GET"]


async def test_the_get_a_303_makes_of_a_one_shot_upload_follows_a_307() -> None:
    """Follow a 307 answering that GET: it asks for the GET's body again, which is none."""
    fake = (
        FakeTransport()
        .reply("POST", "/v1/upload", httpx2.Response(httpx2.codes.SEE_OTHER, headers={"Location": "/v1/a"}))
        .reply("GET", "/v1/a", httpx2.Response(httpx2.codes.TEMPORARY_REDIRECT, headers={"Location": "/v1/b"}))
        .reply("GET", "/v1/b", 200)
    )
    built = client(fake)

    await built.post("upload", expect=nothing, body=Raw(_chunks()))

    assert [(request.method, request.url.path) for request in fake.calls] == [
        ("POST", "/v1/upload"),
        ("GET", "/v1/a"),
        ("GET", "/v1/b"),
    ]
