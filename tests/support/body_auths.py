# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Auths whose hook rewrites the request body: an exchange's nonce in a form, and a token in one (RFC 6750, 2.2).

Each has an unframed twin, which leaves the ``Content-Length`` of the body it writes to the client.
"""

from __future__ import annotations

import itertools
from typing import TYPE_CHECKING, ClassVar, override

import httpx2

from headgate import CachedTokenAuth, Minted, SigningAuth

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator


class Prefixed(httpx2.AsyncByteStream):
    """A stream that sends *prefix* before what *inner* sends, reading *inner* only as it is sent."""

    def __init__(self, prefix: bytes, inner: httpx2.AsyncByteStream) -> None:
        """Send *prefix*, then *inner*."""
        self._prefix, self._inner = prefix, inner

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._prefix
        async for chunk in self._inner:
            yield chunk


class NonceInBody(SigningAuth):
    """A signer that puts a fresh nonce in every body, a GET's too, in place of one an earlier hop sent.

    The body's new length goes with it, unless :attr:`frames` is off.
    """

    credential_headers: ClassVar = frozenset({"api-sign"})
    frames: ClassVar = True

    def __init__(self) -> None:
        """Count nonces from a recent Unix time in milliseconds."""
        super().__init__()
        self._nonces = itertools.count(1700000000001)

    @override
    def sign(self, request: httpx2.Request, now: float) -> None:
        form = request.content.partition(b"&")[2] if request.content.startswith(b"nonce=") else request.content
        body = b"nonce=%d&%s" % (next(self._nonces), form)
        request.stream = httpx2.ByteStream(body)
        if self.frames:
            request.headers["Content-Length"] = str(len(body))
        request.headers["API-Sign"] = "sig"


class UnframedNonceInBody(NonceInBody):
    """The same signer, leaving the length of the body it writes to the client."""

    frames: ClassVar = False


class TokenInBody(CachedTokenAuth):
    """A token sent as the form body's ``access_token``, declared as the parameter it is. Each mint is counted."""

    credential_params: ClassVar = frozenset({"access_token"})
    frames: ClassVar = True

    def __init__(self) -> None:
        """Start with no mints."""
        self.mints = 0

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        self.mints += 1
        yield Minted("tok", 3600.0)

    @override
    def attach(self, request: httpx2.Request, token: str) -> None:
        body = b"access_token=%s&%s" % (token.encode(), request.content)
        request.stream = httpx2.ByteStream(body)
        if self.frames:
            request.headers["Content-Length"] = str(len(body))


class UnframedTokenInBody(TokenInBody):
    """The same token auth, leaving the length of the body it writes to the client."""

    frames: ClassVar = False
