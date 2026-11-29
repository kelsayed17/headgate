# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""The SSRF guard in the two places it runs: the default network transport, and a request hook for any other.

**Pinning happens at connect time.** :class:`PinnedHTTPTransport` gives httpx2's connection pool a network backend
that resolves the host, vets every address, and connects to a vetted address in the same step, so the address checked
is the address connected and a rebinding DNS answer has no window to switch targets. A pooled connection stays pinned
to the address it was opened to for as long as it lives. The request keeps its host name, so the pool keys connections
by name, TLS sends that name as SNI and verifies the certificate against it, and HTTP/2's ``:authority`` carries it,
all as without the guard.

Rewriting the request URL to the resolved IP (with the name moved to ``Host`` and the ``sni_hostname`` extension) would
pin too, but the pool would then key connections by IP: a request to one name could ride a TLS connection
authenticated for another name on the same address, which is exactly the substitution a DNS attacker wants. It would
also put the IP into ``response.url``, relative redirects and the credential origin rule.

**A transport that takes the guard** (``headgate.curl.AsyncCurlTransport``) holds a binding the client's guard is bound
to when the client is built (``headgate._curl.guard_binding``), and resolves, vets and pins each request itself through
:func:`vet_request`, as the default transport does.

**Any other custom transport** (``HttpOptions(transport=...)``) resolves names itself, so the guard cannot choose its
address: :func:`address_hook` vets every hop as a request hook, which refuses a forbidden host before anything is
sent, but the transport's own lookup could still be answered differently a moment later. The stack runs the same hook
again below the client's last middleware, on an attempt the middleware moved to another origin (see
:mod:`headgate._stack`).
"""

import asyncio
import contextlib
import ssl
from collections.abc import Awaitable, Callable, Iterable
from typing import Final, override

import httpcore2
import httpx2
from httpcore2._backends.anyio import AnyIOBackend
from httpcore2._backends.base import SOCKET_OPTION

from headgate.security._addresses import AddressGuard

__all__ = ["VETTED_ORIGIN", "PinnedHTTPTransport", "address_hook", "vet_request"]

#: The request extension holding the origin the SSRF guard last vetted the request for, set only once it was admitted:
#: a layer that must vet a request someone may have moved compares the request's origin with it.
VETTED_ORIGIN: Final = "headgate.vetted_origin"


class _VettingBackend(httpcore2.AsyncNetworkBackend):
    """A network backend that connects only to addresses its guard vetted, resolving and vetting on every connect."""

    def __init__(self, guard: AddressGuard) -> None:
        """Vet through *guard*, and connect through httpcore2's asyncio backend."""
        self._guard = guard
        self._backend = AnyIOBackend()

    @override
    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[SOCKET_OPTION] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        # The lookup counts against the connect timeout, as it does for an unguarded connection.
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        try:
            async with asyncio.timeout(timeout):
                found = await self._guard.lookup(host, port)
        except TimeoutError as exc:
            raise httpcore2.ConnectTimeout(str(exc)) from exc
        except OSError as exc:
            raise httpcore2.ConnectError(str(exc)) from exc
        # Judged outside the lookup's mapping: what the check raises is its own, never a failed lookup.
        addresses = self._guard.judge(host, found)
        # Each vetted address in turn, as an unguarded connect falls back along the resolver's answer, after a refusal
        # or a timeout. Each gets an even share of the time left, so one that hangs cannot spend the whole timeout.
        *earlier, last = addresses
        for index, address in enumerate(earlier):
            share = None if deadline is None else (deadline - loop.time()) / (len(addresses) - index)
            with contextlib.suppress(httpcore2.ConnectError, httpcore2.ConnectTimeout):
                return await self._backend.connect_tcp(address, port, share, local_address, socket_options)
        left = None if deadline is None else deadline - loop.time()
        return await self._backend.connect_tcp(last, port, left, local_address, socket_options)


class PinnedHTTPTransport(httpx2.AsyncHTTPTransport):
    """httpx2's HTTP/2-capable transport, connecting only to addresses an :class:`AddressGuard` vetted.

    The transport ``Client`` builds when ``SecurityOptions(block_private_hosts=True)`` and no custom transport
    is given. A refused address raises :class:`~headgate.errors.ForbiddenDestinationError` from the send; a name that
    does not resolve raises ``httpx2.ConnectError``, as it would unguarded. It reads no environment and cannot use a
    proxy, since a proxy resolves the target itself.
    """

    def __init__(self, guard: AddressGuard, *, ssl_context: ssl.SSLContext | None, limits: httpx2.Limits) -> None:
        """Connect through *guard*, verifying TLS with *ssl_context* (the default trust store when ``None``)."""
        context = httpx2.create_ssl_context(trust_env=False) if ssl_context is None else ssl_context
        super().__init__(verify=context, http2=True, limits=limits, trust_env=False)
        # httpx2 does not take a network backend, so the pool it built is replaced by an identical one that has one.
        self._pool = httpcore2.AsyncConnectionPool(
            ssl_context=context,
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            http1=True,
            http2=True,
            network_backend=_VettingBackend(guard),
        )


def address_hook(guard: AddressGuard) -> Callable[[httpx2.Request], Awaitable[None]]:
    """Build a request hook vetting every hop's host through *guard*, for a transport that resolves names itself.

    A refused host raises :class:`~headgate.errors.ForbiddenDestinationError`; a name that does not resolve raises
    ``httpx2.ConnectError``, the failure the transport would have raised.
    """

    async def vet(request: httpx2.Request) -> None:
        # The origin vet_request checks, read before its lookup awaits, so a move meanwhile is never marked as vetted.
        origin = httpx2.Origin(request.url)
        await vet_request(guard, request)
        # Marked once admitted, never before: a retry or a hedge of a request moved since carries the mark of where it
        # was, and is vetted again where it is now.
        request.extensions[VETTED_ORIGIN] = origin

    return vet


async def vet_request(guard: AddressGuard, request: httpx2.Request) -> tuple[str, ...]:
    """Return the addresses *guard* allows *request*'s host to be connected to, in the resolver's order.

    The lookup counts against the request's connect timeout, as it does for an unguarded connection.

    :raises ForbiddenDestinationError: when any address is refused.
    :raises httpx2.ConnectError: when the name does not resolve.
    :raises httpx2.ConnectTimeout: when the lookup outlasts the connect timeout.
    """
    url = request.url
    host = url.raw_host.decode("ascii")
    try:
        async with asyncio.timeout(request.extensions.get("timeout", {}).get("connect")):
            found = await guard.lookup(host, url.origin.port or 0)
    except TimeoutError as exc:
        msg = f"resolving {host} timed out"
        raise httpx2.ConnectTimeout(msg, request=request) from exc
    except OSError as exc:
        msg = f"could not resolve {host}: {exc}"
        raise httpx2.ConnectError(msg, request=request) from exc
    # Judged outside the lookup's mapping: what the check raises is its own, never a failed lookup.
    return guard.judge(host, found)
