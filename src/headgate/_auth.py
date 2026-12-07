# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Provider-agnostic ``httpx2.Auth`` classes: static headers, query parameters, per-request signatures, minted tokens.

``httpx2.AsyncClient`` runs ``auth.async_auth_flow(request)`` once per logical request, above the transport stack, so a
re-send by the retry transport repeats the credential the flow stamped. :class:`SigningAuth` is the exception: its flow
only marks the request (:data:`SIGNER_EXT`), and the transport stack signs every attempt inside the retry layer, so a
retry or a hedge carries a fresh signature. A provider's own signer (a JWT signed with a vendor key, an HMAC over the
request) belongs in that provider's client, as a :class:`SigningAuth` subclass.

**An explicit ``headers=`` or ``params=`` from the caller wins a clash.** Every class here merges setdefault-style,
because the flow runs at send time and a plain assignment would override the caller.

Every class here is an :class:`Auth`, the one type ``Client(auth=)`` takes: it declares the headers and query
parameters it stamps (``credential_headers``, ``credential_params``), so the client withholds them from any origin it
does not trust (:mod:`headgate.security`), and it names the credential it carries (``credential_identity()``), so a
cache can keep one credential's responses from another's. The identity is the secret material itself; it is hashed,
never logged or stored.

Only the async flow is implemented; the clients are async-only.
"""

import asyncio
import copy
import functools
import inspect
import math
import secrets
import threading
import weakref
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from types import UnionType
from typing import Any, ClassVar, Final, cast, final, get_args, get_origin, override

import httpx2

from headgate._body import read_capped
from headgate._core import (
    FRAMING,
    UNDECLARABLE,
    CallContext,
    Clock,
    Slot,
    Timing,
    check_default_headers,
    check_header_value,
    check_kind,
    check_number,
    check_str_mapping,
    current_timing,
    named,
    origin_text,
    refuse_undeclarable,
    sealed,
    sendable_header_value,
    type_text,
)
from headgate._core._time import layers_of
from headgate._errors import ClientError
from headgate._failures import (
    CallSite,
    hop_status_error,
    loggable_url,
    mint_error,
    reader_misuse,
    shorten,
    transport_error,
)
from headgate._url import redact_secrets, register_secret_params, with_query_pairs
from headgate.errors import ClientConfigurationError, ResponseParseError
from headgate.retry._policy import REPLAYABLE_BODY
from headgate.security._credentials import (
    ALWAYS_WITHHELD,
    AUTH_HOP,
    AUTH_SENDING,
    BODY_STAMPED,
    CHAIN_ORIGIN,
    COPIED_HEADERS,
    SENT_BY,
    Sender,
    check_declarations,
    sends_body,
)

__all__ = [
    "AUTH_HOP",
    "AUTH_SENDING",
    "FRESH_TOKEN_S",
    "MINTING",
    "SIGNED_HOP",
    "SIGNER_EXT",
    "Auth",
    "BearerAuth",
    "CachedTokenAuth",
    "CallAnswerError",
    "Minted",
    "QueryParamAuth",
    "SigningAuth",
    "StaticHeaderAuth",
    "check_timing",
    "derives_from",
    "flow_name",
    "hold_timing",
    "hop_request",
    "mark_minting",
    "mark_raised_by_the_flow",
    "mint_hop_failure",
    "raised_by_the_flow",
    "refuse_auth_headers",
    "refuse_jar_cookie",
    "refuse_undeclared",
    "settled",
    "ships_its_flow",
    "signed",
    "stamped_names",
    "unsigned",
    "was_checked",
]


def derives_from(value: object, base: type) -> bool:
    """Return whether *value*, a class or an instance, derives from *base* by its own bases.

    ``isinstance`` and ``issubclass`` against an ABC also read its caches, which a class refused while it was being
    defined (one of two auth bases, say) poisons until it is collected: it lingers among its bases' subclasses with no
    ABC data of its own, so a check reads its first base's, and a ``SigningAuth`` subclass reads as a
    ``CachedTokenAuth``. The class's own MRO holds what it derives from, whatever was refused beside it.
    """
    return base in (value if isinstance(value, type) else type(value)).__mro__


#: True on a call's context while its auth waits for the mint lock or mints under it, runs its flow's own code, or has
#: a request of its own in flight, so the call's deadline passing then is not charged to the API origin's breaker: the
#: time went to the credential host or the flow. A raise or cancellation leaves it set, for the client to read on the
#: way out.
MINTING = Slot[bool]("minting")

#: The mark on an ``OSError`` or ``httpx2.HTTPError`` an auth flow's own code raised (see :func:`raised_by_the_flow`).
_FLOW_RAISED: Final = "headgate.raised_by_the_flow"

#: The request extension holding the :class:`SigningAuth` that signs the request. Its flow sets it on a request it
#: signs, and the transport stack calls its :meth:`~SigningAuth.sign` on every attempt to an origin the credential guard
#: trusts, after the rate-limit wait and before the guard, when it is the client's own ``auth``.
#: httpx2 hands a request's extensions to the redirects that follow it, so each such hop is signed for its own origin; a
#: hop to any other goes out unsigned. ``sign`` writes on a copy of each hop it signs, so nothing it wrote rides a
#: redirect.
SIGNER_EXT: Final = "headgate.signer"

#: The request extension the transport stack sets on a hop it signs: a weak reference to that hop, since a redirect hop
#: starts from the last hop's extensions, so a hop is signed when the mark names it. The flow re-sends a 401 only to a
#: hop it signed.
SIGNED_HOP: Final = "headgate.signed_hop"

#: The most of a mint flow's hop response that is read, in decompressed bytes. A token response is a few hundred bytes,
#: and a cookie-plus-crumb page a few dozen KiB; past this the hop is refused as ``ResponseTooLargeError``.
_MAX_MINT_RESPONSE_BYTES = 1024 * 1024

#: Each hop a :class:`CachedTokenAuth` mint yielded, as :func:`_prepare_hop` prepared it, and the origin it addressed:
#: what a flow driving the auth's flow passes on as a mint's, rather than one marked :data:`AUTH_HOP` by whoever set its
#: extensions, or moved to another origin after.
_MINT_HOPS: Final = weakref.WeakKeyDictionary[httpx2.Request, httpx2.Origin]()

#: A token rejected within this many seconds of being minted is not re-minted: it is not stale, so a fresh one carries
#: the same authority and is rejected the same way. See :class:`CachedTokenAuth`.
FRESH_TOKEN_S = 60.0


@dataclass(frozen=True, slots=True, kw_only=True)
class _Held[T]:
    """A cached token, with when it was minted, is due for a refresh and expires: instants on the auth's clock.

    A monotonic clock is immune to wall-clock steps. ``minted_at`` is ``-inf`` for a token whose age is unknown.
    """

    token: T
    minted_at: float
    due_at: float
    expires_at: float


@dataclass(frozen=True, slots=True)
class _Failed:
    """A mint that failed: the number it was started as, and what it raised, copied as it was raised."""

    attempt: int
    error: ClientError

    def raised(self) -> ClientError:
        """Return a copy of the error for one more call to raise: its own traceback, and notes of its own."""
        return _copied(self.error)


def _copied(error: ClientError) -> ClientError:
    """Return a copy of *error* that shares no traceback and no notes list with it."""
    copied = copy.copy(error).with_traceback(None)
    copied.__notes__ = list(getattr(error, "__notes__", ()))
    return copied


async def _buffer_unless_headgate(request: httpx2.Request, context: CallContext | None) -> None:
    """Buffer *request*'s body for a 401's re-send when it is sent by a bare httpx2 client (no *context*).

    A headgate client marks a body that cannot be sent twice (``REPLAYABLE_BODY``), and the flow re-sends only one that
    can, so its uploads stream; a bare client says nothing, so its body is read into memory first. httpx2 honors
    ``requires_request_body`` only in its default flows, which :class:`CachedTokenAuth` replaces.
    """
    if context is None:
        await request.aread()


def mark_minting(context: CallContext | None, *, minting: bool) -> None:
    """Record on *context*, when the request has one, whether its auth mints, runs its own code or sends its own."""
    if context is not None:
        context.put(MINTING, value=minting)


def mark_raised_by_the_flow(error: BaseException) -> None:
    """Mark *error*, which an auth flow's own code raised, for the client to raise as it is."""
    vars(error)[_FLOW_RAISED] = True


def raised_by_the_flow(error: BaseException) -> bool:
    """Return whether an auth flow's own code raised *error*, so the client raises it as it is.

    An ``OSError`` or an ``httpx2.HTTPError`` the flow raised itself (a key file that is missing, a vendor library's
    ``ConnectError``) would otherwise be taken for a send's failure: mapped onto ``TransportError``, charged to the
    origin's breaker, and a ``TimeoutError`` taken for the call's deadline.
    """
    return vars(error).get(_FLOW_RAISED) is True


class CallAnswerError(Exception):
    """Carries an answer of the call's own that an auth flow raised ``httpx2.HTTPStatusError`` on after another send.

    The call goes on with it as if the flow had ended on it, since httpx2 hands back only a flow's last answer as the
    call's. httpx2 read it in full when the flow answered it with another request.
    """

    def __init__(self, response: httpx2.Response) -> None:
        """Carry *response*."""
        super().__init__()
        self.response = response


async def _drop_body(response: httpx2.Response) -> None:
    """Close the body of a response an auth flow answers with a re-send, and leave it empty.

    httpx2 reads in full each response a flow answers with another request, below ``max_response_bytes``, to keep it in
    the call's history; nothing reads a re-sent 401's body, so it is closed unread, as a followed redirect's is.
    """
    # Closed through a response of its own, so *response* is not marked closed: httpx2 still reads it for the history.
    await httpx2.Response(response.status_code, stream=response.stream).aclose()
    response.stream = httpx2.ByteStream(b"")


def _identity(pairs: Iterable[tuple[str, str]]) -> bytes:
    """Encode name-value *pairs* as unambiguous bytes, in sorted order: each part length-prefixed, as a netstring."""
    encoded = bytearray()
    for part in (part for pair in sorted(pairs) for part in pair):
        raw = part.encode()
        encoded += b"%d:%b," % (len(raw), raw)
    return bytes(encoded)


def mint_hop_failure(exc: httpx2.HTTPError | OSError) -> ClientError | None:
    """Return the ``ClientError`` a failure of an auth's own request (a mint's hop included) means, or ``None``.

    httpx2 raises an own request's network failure outside the auth flow, and a flow's ``raise_for_status()`` on its
    answer through the flow, so the client maps them here: as that request's failure, named for the auth class and the
    request (``POST https://login.example/token (own request)``, or ``(token mint)`` for a mint's hop), its URL with
    every query value redacted, never the API call's. A status is judged as a token endpoint's
    (:func:`~headgate._failures.hop_status_error`).
    """
    request = hop_request(exc)
    if request is None:
        return None
    source = str(request.extensions.get(SENT_BY, "token mint"))
    sender = request.extensions.get(AUTH_HOP)
    what = sender.value if isinstance(sender, Sender) else Sender.MINT.value
    if isinstance(exc, httpx2.HTTPStatusError):
        return hop_status_error(exc, source=source, what=what)
    url = loggable_url(str(request.url), every_value=True)
    return transport_error(exc, CallSite(source, request.method, f"{url} ({what})"))


def hop_request(exc: BaseException) -> httpx2.Request | None:
    """Return the auth's own request (see :data:`AUTH_HOP`) *exc* was raised for, or ``None`` for any other.

    httpx2 stamps the failing request on every ``RequestError`` it raises, and the answered request on an
    ``HTTPStatusError``, so the marker survives to the catch site.
    """
    if not isinstance(exc, httpx2.RequestError | httpx2.HTTPStatusError):
        return None
    try:
        request = exc.request
    except RuntimeError:  # httpx2 raises when the error was built without a request, as a transport double may do
        return None
    return request if request.extensions.get(AUTH_HOP) else None


class _Recorded(httpx2.AsyncByteStream):
    """Pass a response's raw body through, keeping a copy of each chunk, so the body can be replayed once it is read."""

    def __init__(self, raw: AsyncGenerator[bytes]) -> None:
        """Pass *raw*'s chunks through."""
        self._raw = raw
        self.chunks: list[bytes] = []

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._raw:
            self.chunks.append(chunk)
            yield chunk

    @override
    async def aclose(self) -> None:
        """Close the raw body, and so the response it comes from."""
        await self._raw.aclose()


async def _read_hop(response: httpx2.Response, source: str, sender: Sender = Sender.MINT) -> httpx2.Response:
    """Read the response to an auth's own request, a mint flow's hop included, up to 1 MiB, and return it read.

    httpx2 hands an auth flow each response unread, and reads it itself only after the flow has answered, so the flow
    would see ``ResponseNotRead`` on ``.content`` or ``.json()``. The body is read through a copy that counts the
    decompressed bytes (:func:`~headgate._body.read_capped`), and *response* is then given its raw bytes back to read
    for itself: httpx2 reads the same response again to keep it in the call's history. Past the cap the read raises
    ``ResponseTooLargeError``, naming the token mint or the own request (*sender*), so a hostile token host cannot make
    the flow buffer without end.
    """
    request = response.request
    site = CallSite(source, request.method, f"{loggable_url(str(request.url), every_value=True)} ({sender.value})")
    network = httpx2.Response(response.status_code, stream=response.stream)
    raw = _Recorded(network.aiter_raw())
    decoded = httpx2.Response(response.status_code, headers=response.headers, stream=raw, request=request)
    try:
        await read_capped(decoded, _MAX_MINT_RESPONSE_BYTES, site)
    finally:
        # Closed whether it was read or refused unread (by its Content-Length), so its pooled connection goes back.
        await network.aclose()
        response.stream = httpx2.ByteStream(b"".join(raw.chunks))
    await response.aread()
    return response


def _the_calls_credentials(auth: Auth) -> frozenset[str]:
    """Return the headers (lower case) a call carries a credential in: those every auth may set, and *auth*'s own."""
    return ALWAYS_WITHHELD | frozenset(name.lower() for name in auth.credential_headers)


def _prepare_hop(
    hop: object,
    call: httpx2.Request,
    source: str,
    sender: Sender = Sender.MINT,
    *,
    credentials: frozenset[str] | None = None,
) -> httpx2.Request:
    """Return *hop*, a request *source*'s mint (or flow, *sender*) sends of its own for *call*, marked as its own.

    The marks are :data:`AUTH_HOP` (*sender*) and the :data:`~headgate.security._credentials.CHAIN_ORIGIN` the
    credential guard trusts the hop at, for itself, and holds its redirects to, and the names of the headers it carries
    with the call's values (:data:`~headgate.security._credentials.COPIED_HEADERS`), which the guard withholds there: a
    copy of the call's headers carries the client's, the view's and the call's. Of a mint's hop only the call's
    *credentials* count (``Authorization``, ``Proxy-Authorization``, ``Cookie``, the names its auth declares): a header
    the mint sets with the value the client sets everywhere (a provider's ``X-Client-Id``) is the token endpoint's to
    get. A mint's hop is recorded as one (:data:`_MINT_HOPS`), and one that copies the call's ``Cookie`` loses it here
    at any origin but the call's own, a trusted one's included: the jar scopes a cookie to its domain, and would never
    send the API's session to the token host. A hop that sets no ``timeout`` extension of its own takes the call's: a
    request built by hand has none, and a token host that never answered would hold the call, and the mint's lock,
    until the deadline. Either way the hop's timeouts are cut to the time the call's deadline leaves. A hop that sets no
    ``User-Agent`` takes the call's, the client's: httpx2 adds a client's own headers only to the requests it builds. A
    hop built with the call's extensions is held to no call's context, so its sends are its own, retried under the
    client's policy, and none of them is a send of the call's.

    :raises TypeError: for a step that is no request (the token alone, or a tuple of it and its lifetime), named by its
        type alone, since it may be the token.
    :raises ValueError: for a hop to a relative URL: httpx2 sends a hop as it is, not joined onto ``base_url``.
    """
    if not isinstance(hop, httpx2.Request):
        msg = (
            f"{source}.mint yields each request the mint needs, then Minted(token, lifetime) (got {named(hop)}): "
            "wrap the token and the seconds it lives in Minted"
        )
        raise TypeError(msg)
    if not hop.url.is_absolute_url:
        msg = (
            f"{source}.mint yielded a request to a relative URL, {loggable_url(str(hop.url), every_value=True)}: a hop "
            "needs an absolute URL, since it is sent as it is, not joined onto base_url, so write the token endpoint's "
            "in full, such as https://login.example/token"
        )
        raise ValueError(msg)
    extensions = {key: value for key, value in hop.extensions.items() if not isinstance(value, CallContext)}
    extensions |= {AUTH_HOP: sender, SENT_BY: source, CHAIN_ORIGIN: origin_text(hop.url.origin)}
    extensions[COPIED_HEADERS] = frozenset(
        name
        for name in hop.headers
        if (credentials is None or name in credentials) and hop.headers.get_list(name) == call.headers.get_list(name)
    )
    timeout = call.extensions.get("timeout")
    if "timeout" not in extensions and isinstance(timeout, dict):
        extensions["timeout"] = dict(timeout)
    hop.extensions = extensions
    if sender is Sender.MINT:
        _MINT_HOPS[hop] = hop.url.origin
        if "cookie" in extensions[COPIED_HEADERS] and hop.url.origin != call.url.origin:
            del hop.headers["Cookie"]
    if (agent := call.headers.get("user-agent")) is not None:
        hop.headers.setdefault("User-Agent", agent)
    context = CallContext.find(call)
    if context is not None:
        context.fit_timeouts(hop)
    return hop


class Auth(httpx2.Auth, ABC):
    """An ``httpx2.Auth`` that declares what it stamps: the one type ``Client(auth=)`` takes.

    It is the :class:`~headgate.security.CredentialStamper` contract made a base class, so its three members are
    abstract here. It is a ``CredentialStamper`` by its shape, not by deriving from the protocol, which would put the
    protocol's ``(*args, **kwargs)`` constructor in every subclass's place and shadow a sibling base's.

    A subclass declares the headers and query parameters its flow sets, in :attr:`credential_headers` and
    :attr:`credential_params` (a ``frozenset`` of names each, as class attributes or properties, empty when it stamps
    none of that kind), and names the credential they stand for in :meth:`credential_identity`. The client withholds
    exactly the declared names from any origin it does not trust, and the cache keeps them out of storage and keeps one
    credential's entries from another's. A plain ``httpx2.Auth`` declares nothing, so ``Client()`` refuses it: a
    third-party auth is wrapped in a subclass that declares its names, and a fixed header is a
    :class:`StaticHeaderAuth`. A subclass that leaves a member out cannot be built, and one whose declaration is a
    class attribute is checked when it is defined: each must be a ``frozenset`` of names, not all of them one character
    long, as ``frozenset("X-Api-Key")`` is. A declaration through a property is checked when a client is built. Its
    ``async_auth_flow`` must be an async generator function, checked when it is defined, and its identity ``bytes``
    (or another buffer), checked where a client's cache reads it, as the client is built.

    Once a redirect that changed the call's method (a POST a 303 made a GET) carried the call's request to an answer,
    of any status, the server answered the call, and the call goes on as that redirected request: a later yield of the
    call's own request is sent as a new copy of it, with the credential the yield carries (but a declared parameter the
    redirect's URL holds keeps the server's value), so the POST is never sent again.

    Every request the flow yields is the call's (one carrying the call's extensions: the call's own request, or a
    rebuild of it with ``extensions=request.extensions``) or one it marked as its own with :meth:`own_request`, which
    goes as it is; any other raises ``TypeError`` before it is sent. A body the flow writes on a request of the call's
    goes only to ``base_url``'s origin and ``SecurityOptions(trusted_origins=)``; one it only read is the call's still.
    What the flow's own code raises is raised as it is, but for an httpx2 error on a request the flow sent: an
    ``HTTPStatusError`` on an answer to the call, which the call reads as its own answer, or on its own request's, which
    fails as that request's, and a network error on either, which fails as that request's failure.
    """

    def __init_subclass__(cls, **kwargs: object) -> None:
        """Refuse a declaration given as a class attribute that is not a frozenset of names, or splits a name.

        Refuse an ``auth_flow`` override too, below one of headgate's own ``async_auth_flow``: a client runs only
        ``async_auth_flow``, and headgate's never calls ``auth_flow``. An ``async_auth_flow`` of your own may drive
        ``auth_flow``, so one below it is yours to override; one that is not an async generator function is refused,
        since httpx2 cannot drive it. It marks *cls* as checked, so a class below a base
        whose ``__init_subclass__`` skips ``super()``, and so escapes every check here and in ``SigningAuth`` and
        ``CachedTokenAuth``, is refused by ``Client()``.
        """
        super().__init_subclass__(**kwargs)
        declared = {name: getattr(cls, name) for name in ("credential_headers", "credential_params")}
        # A property (or other descriptor) reads per instance, so the client checks it when it is built.
        check_declarations(
            cls.__name__, **{name: value for name, value in declared.items() if not _is_descriptor(value)}
        )
        flow = _flow_owner(cls)
        if cls.auth_flow is not httpx2.Auth.auth_flow and _ships(flow):
            msg = (
                f"{cls.__name__} overrides auth_flow, which {flow.__name__}'s async_auth_flow, the flow a client runs, "
                "never calls: a header computed per request belongs in a SigningAuth's sign()"
            )
            raise TypeError(msg)
        _check_flow(cls)
        setattr(cls, _CHECKED, True)

    @property
    @abstractmethod
    def credential_headers(self) -> frozenset[str]:
        """The headers this auth sets (compared case-insensitively)."""

    @property
    @abstractmethod
    def credential_params(self) -> frozenset[str]:
        """The query parameters this auth sets."""

    @abstractmethod
    def credential_identity(self) -> bytes:
        """Return stable bytes naming the credential (its secret material); never stored, only hashed."""

    @property
    def own_request_origins(self) -> frozenset[str]:
        """The origins this auth's own requests (:meth:`own_request`) may go to besides the trusted ones: none.

        A ``frozenset`` of origins, written as ``SecurityOptions(trusted_origins=)`` takes them
        (``"https://auth.registry.example"``), as a class attribute or a property, read and checked where a client is
        built. A request of the flow's own addressed to an origin that is neither ``base_url``'s, nor a trusted one,
        nor declared here is refused before it is sent, since a server may have named it (a 401's realm). A
        :class:`CachedTokenAuth` mint's hops need none: a mint addresses its token endpoint from its own configuration.
        """
        return frozenset()

    def own_request(self, request: httpx2.Request, /) -> httpx2.Request:
        """Mark *request*, one this auth's flow sends of its own (a token exchange, a login), as its own; return it.

        A flow yields what this returns, ``token = yield self.own_request(httpx2.Request("POST", url, data=form))``, and
        every request it yields is the call's (one carrying the call's extensions) or such an own request: any other
        raises ``TypeError`` before it is sent. Under a headgate client an own request goes only to ``base_url``'s
        origin, a trusted one, or one this auth declares in :attr:`own_request_origins`, since a server may have named
        any other (a 401's realm): one addressed elsewhere is refused before anything is sent. At its origin it is
        trusted for itself, as a :class:`CachedTokenAuth` mint's hop is: it carries there what the flow put on it, and
        nothing a middleware set, nor what it carries with the call's values, unless that origin is trusted. One
        carrying a credential of the call's (a copy of the call's headers) raises ``TypeError`` where it is yielded,
        unless that origin is trusted with the call's credentials (``base_url``'s, or one of ``trusted_origins``); one
        carrying the call's ``Cookie`` raises it at any origin but the call's own. A redirect off that origin is
        refused, and a flow follows one itself only with ``follow_redirects=False`` on the call, which hands it the
        redirect. It takes the call's timeouts, cut to what the call's deadline leaves, and the call's ``User-Agent``,
        unless it sets its own; its sends are its own, retried under the client's retry policy and none of them a send
        of the call's; its answer arrives read, up to 1 MiB; its failure is named for this auth and its request, never
        the call's, with every query value redacted, as httpx2's log line shows it; it is never looked up in the cache
        nor stored; and a ``CassetteFilter`` refuses it, since no cassette can hold it. Its headers and query parameters
        need no declaration. A flow that ends on an own request raises its error, or ``TypeError`` after its success,
        since httpx2 takes a flow's last answer for the call's. Under a bare ``httpx2.AsyncClient`` nothing reads the
        mark.

        *request*'s ``Host`` is set to its own URL's, so one copied from the call's headers names the host it goes to.

        :raises TypeError: for anything but an ``httpx2.Request``, named by its type alone; for a ``Content-Length`` or
            a ``Transfer-Encoding`` that does not frame its own body (one copied from the call's headers); and while a
            :class:`CachedTokenAuth` mints, since every request a mint yields is its own already.
        :raises ValueError: for a relative URL: an own request is sent as it is, not joined onto ``base_url``.
        """
        owner = type(self).__name__
        if AUTH_SENDING.get() is Sender.MINT:
            msg = (
                f"{owner}.own_request() was called while a CachedTokenAuth mints: every request a mint yields is its "
                "own already, so yield it as it is"
            )
            # Marked as the caller's own mistake, so the mint's failure mapping raises it as it is.
            raise reader_misuse(msg)
        where = f"{owner}.{flow_name(self)}"
        if not isinstance(request, httpx2.Request):
            msg = (
                f"{where} passed own_request() what is no request: it takes the httpx2.Request the flow sends of its "
                f"own, and returns it marked (got {named(request)})"
            )
            raise TypeError(msg)
        if not request.url.is_absolute_url:
            msg = (
                f"{where} passed own_request() a request to a relative URL, "
                f"{loggable_url(str(request.url), every_value=True)}: an own request is sent as it is, not joined onto "
                "base_url, so write its URL in full, such as https://login.example/token"
            )
            raise ValueError(msg)
        _refuse_foreign_framing(where, request)
        request.headers["Host"] = request.url.netloc.decode("ascii")
        request.extensions[AUTH_HOP] = Sender.OWN
        return request


def _refuse_foreign_framing(where: str, request: httpx2.Request) -> None:
    """Refuse *request* when its framing headers frame another body than its own, as ones copied from the call's do.

    A body in memory is framed by its ``Content-Length`` alone, which is its own length; a streamed one is left to the
    send, which holds it to its length.

    :raises TypeError: naming *where*, the flow that passed the request.
    """
    stream = request.stream
    if not isinstance(stream, httpx2.ByteStream):
        return
    lengths = request.headers.get_list("content-length")
    if "transfer-encoding" in request.headers or lengths not in ([], [str(len(b"".join(stream)))]):
        msg = (
            f"{where} passed own_request() a request whose Content-Length or Transfer-Encoding frames another body "
            "(one copied from the call's headers, say): build its headers without them, and httpx2 frames the body it "
            "sends"
        )
        raise TypeError(msg)


def _flow_owner(cls: type) -> type:
    """Return the class of *cls*'s MRO that defines the ``async_auth_flow`` it runs."""
    return next(klass for klass in cls.__mro__ if "async_auth_flow" in vars(klass))


def _ships(owner: type) -> bool:
    """Return whether *owner*, a class, is headgate's own."""
    return owner.__module__ == "headgate" or owner.__module__.startswith("headgate.")


def flow_name(auth: Auth) -> str:
    """Return the name of the flow *auth* wrote: ``auth_flow`` when the ``async_auth_flow`` it runs is httpx2's own."""
    return "auth_flow" if _flow_owner(type(auth)) is httpx2.Auth else "async_auth_flow"


def ships_its_flow(auth: Auth) -> bool:
    """Return whether the flow *auth* runs is one headgate ships: a static auth's, a ``SigningAuth``'s or a mint's.

    Such a flow marks what it sends of its own itself, and runs no code of the caller's that could send.
    """
    return _ships(_flow_owner(type(auth)))


#: The class attribute :meth:`Auth.__init_subclass__` sets on each class it checks, read from the class's own namespace.
_CHECKED: Final = "_headgate_checked"


def was_checked(auth: Auth) -> bool:
    """Return whether *auth*'s own class went through :meth:`Auth.__init_subclass__` when it was defined."""
    return vars(type(auth)).get(_CHECKED) is True


def _is_descriptor(value: object) -> bool:
    """Return whether *value*, read off a class, is a descriptor such as a property, not a declared value."""
    return hasattr(type(value), "__get__")


#: The two declarations every auth makes.
_DECLARATIONS: Final = ("credential_headers", "credential_params")


def _declares_names(cls: type) -> bool:
    """Return whether *cls* declares a header or parameter, and register the parameters as secret, for redaction.

    :raises TypeError: for a declaration through a property: a ``SigningAuth`` or ``CachedTokenAuth`` declares in
        class attributes, which are checked when the class is defined.
    """
    headers, params = (getattr(cls, name) for name in _DECLARATIONS)
    for name, value in zip(_DECLARATIONS, (headers, params), strict=True):
        # Auth.__init_subclass__ refused any other class attribute that is not a frozenset of names.
        if not isinstance(value, frozenset):
            msg = (
                f"{cls.__name__}.{name} is declared through a property: declare it as a class attribute, such as "
                f"{name} = frozenset({{'X-Signature'}}), which is checked when the class is defined"
            )
            raise TypeError(msg)
    register_secret_params(params)
    return bool(headers or params)


def _refuse_final_overrides(cls: type, base: type, hooks: str) -> None:
    """Refuse *cls* overriding a member *base* marks ``@final``, as ty does, naming its *hooks*.

    The flow holds the guarantees the hooks rely on (every attempt signed, one re-send on a 401), and an override of it
    failed deep inside the call. A class of both ``SigningAuth`` and ``CachedTokenAuth`` is refused first, in its own
    words: it inherits one base's flow, which the other's check would take for an override it never wrote.
    """
    if derives_from(cls, SigningAuth) and derives_from(cls, CachedTokenAuth):
        msg = (
            f"{cls.__name__} subclasses CachedTokenAuth and SigningAuth, which cannot be combined in one auth: each "
            "runs a flow of its own. Subclass CachedTokenAuth for the token, and sign each attempt in a middleware, "
            "which sees the token on the request and declares what it sets"
        )
        raise TypeError(msg)
    for name, member in vars(base).items():
        if getattr(member, "__final__", False) and getattr(cls, name) is not member:
            msg = (
                f"{cls.__name__} overrides {name}, which {base.__name__} runs itself: its hooks are {hooks}, and a "
                "per-request header belongs in a middleware"
            )
            raise TypeError(msg)


#: How each synchronous hook is written, for the refusal of a coroutine function in its place.
_SYNC_HOOKS: Final = {
    "sign": "def sign(self, request, now)",
    "skips": "def skips(self, request)",
    "attach": "def attach(self, request, token)",
}


def _refuse_async_hooks(cls: type, base: type, *hooks: str) -> None:
    """Refuse *cls* when one of its *hooks* is a coroutine function: *base*'s flow calls each and never awaits it.

    An ``async def sign`` or ``attach`` would set nothing, and an ``async def skips`` returns a coroutine, which is
    truthy, so every request would be skipped. ty reports each; this refuses them for an untyped caller too.
    """
    for hook in hooks:
        if inspect.iscoroutinefunction(getattr(cls, hook)):
            msg = (
                f"{cls.__name__}.{hook} is a coroutine function, which {base.__name__} calls without awaiting, so it "
                f"would never run: write {_SYNC_HOOKS[hook]}, and fetch anything slow it needs before the call"
            )
            raise TypeError(msg)


def _not_async_generator(function: Callable[..., object]) -> str | None:
    """Return what *function* is when it is not an async generator function, or ``None`` when it is one or abstract.

    A decorator's wrapper is judged as it is, before what it wraps (:func:`layers_of`): an async generator function is
    one, whatever it drives (a sync generator, say), and a coroutine or generator function is not, whatever it wraps.
    Only a plain function, a wrapper that ``functools.wraps`` names after the function it calls, is judged by that
    function. *function*'s own abstract mark counts, as ``abc`` reads it, not one a wrapper left behind.
    """
    if getattr(function, "__isabstractmethod__", False):
        return None
    for layer in layers_of(function):
        if inspect.isasyncgenfunction(layer):
            return None
        if inspect.iscoroutinefunction(layer):
            return "coroutine function"
        if inspect.isgeneratorfunction(layer):
            return "generator function"
    return "plain function"


def _check_mint(cls: type[CachedTokenAuth[Any]]) -> None:
    """Refuse a ``mint`` *cls* defines that is not an async generator function, which the flow alone can drive.

    A mint behind a decorator is judged as a flow is (:func:`_not_async_generator`).
    """
    if (kind := _not_async_generator(cls.mint)) is not None:
        msg = (
            f"{cls.__name__}.mint is a {kind}: write async def mint(self, request): ... yield Minted(token, lifetime), "
            "an async generator that yields each request the mint needs and ends with the Minted"
        )
        raise TypeError(msg)


def _check_flow(cls: type[Auth]) -> None:
    """Refuse an ``async_auth_flow`` *cls* runs that is not an async generator function, which httpx2 alone can drive.

    httpx2's own drives ``auth_flow``, so a class that writes neither, or only ``auth_flow``, passes, and a decorator's
    wrapper is judged as it is, then by the function it wraps (:func:`_not_async_generator`). An override of
    ``SigningAuth``'s or ``CachedTokenAuth``'s flow, which each keeps final, is left to that base's refusal of it
    (:func:`_refuse_final_overrides`).
    """
    kind = _not_async_generator(cls.async_auth_flow)
    # The two bases are defined below Auth: their names are read only for a flow that fails, as none of headgate's does.
    if kind is not None and not (derives_from(cls, SigningAuth) or derives_from(cls, CachedTokenAuth)):
        msg = (
            f"{cls.__name__}.async_auth_flow is a {kind}: write async def async_auth_flow(self, request): ... yield "
            "request, an async generator that yields each request to send, as httpx2 drives it"
        )
        raise TypeError(msg)


#: What a request carries before a hook stamps it: its header names (lower case, as httpx2 keys them), its raw query,
#: the values of the headers that frame it, and its body's stream.
type Stamped = tuple[frozenset[str], bytes, tuple[tuple[str, ...], ...], httpx2.SyncByteStream | httpx2.AsyncByteStream]

#: The headers that frame a request, in one order, so a hook's change to any of them is seen.
_FRAMING_ORDER: Final = tuple(sorted(FRAMING))

#: Where ``Content-Length`` falls in :data:`_FRAMING_ORDER`.
_CONTENT_LENGTH: Final = _FRAMING_ORDER.index("content-length")


def stamped_names(request: httpx2.Request) -> Stamped:
    """Return what :func:`refuse_undeclared` compares *request* against after a hook stamps it."""
    framing = tuple(tuple(request.headers.get_list(name)) for name in _FRAMING_ORDER)
    return frozenset(request.headers.keys()), request.url.query, framing, request.stream


#: What an auth declares, as the guard reads it: its header names (lower case) and its query parameter names.
type Declared = tuple[frozenset[str], frozenset[str]]


def declared_by(auth: Auth) -> Declared:
    """Return what *auth* declares now (see :data:`Declared`)."""
    return frozenset(name.lower() for name in auth.credential_headers), auth.credential_params


def refuse_undeclared(
    auth: Auth,
    hook: str,
    request: httpx2.Request,
    before: Stamped,
    *,
    exempt: frozenset[str] = frozenset(),
    declared: Declared | None = None,
) -> None:
    """Raise ``TypeError`` when *hook* set a header or query parameter on *request* that *auth* does not declare.

    *before* is :func:`stamped_names` of the request before the hook ran. The guard withholds only what is declared,
    so an undeclared name would follow the request to any origin; it is refused before anything is sent. Header names
    are compared case-insensitively, and the headers in *exempt* (lower case) need no declaration. *declared* is what
    the guard read when the client was built, or what *auth* declares now. The query is parsed only when the hook
    changed it, since this runs on every attempt. A body the hook rewrote is judged by :func:`settled`.
    """
    _, _, framing, _ = before
    now = tuple(tuple(request.headers.get_list(name)) for name in _FRAMING_ORDER)
    changed = [name for name, was, is_ in zip(_FRAMING_ORDER, framing, now, strict=True) if was != is_]
    if changed == ["content-length"]:
        if "transfer-encoding" in request.headers:
            msg = (
                f"{type(auth).__name__}.{hook} set Content-Length on a chunked request, which HTTP forbids beside "
                "Transfer-Encoding: leave it out, and the body streams chunked"
            )
            raise TypeError(msg)
        # settled holds it to the length of the body the request sends.
        changed = []
    if changed:
        msg = (
            f"{type(auth).__name__}.{hook} changed {', '.join(changed)}, which frames the request: httpx2 sets it, so "
            "a hook leaves it alone, and the client frames a body the hook rewrites (a Host of its own would send the "
            "credential to another name on the same address)"
        )
        raise TypeError(msg)
    headers, query, _, _ = before
    declared_headers, declared_params = declared or declared_by(auth)
    # A header that is never a credential is one a hook may set without declaring it; one that frames the request was
    # judged above.
    added = frozenset(request.headers.keys()) - headers - UNDECLARABLE - exempt - declared_headers
    if request.url.query != query:
        added |= frozenset(request.url.params) - frozenset(httpx2.QueryParams(query)) - declared_params
    refuse_names(auth, hook, added)


def refuse_names(auth: Auth, hook: str, undeclared: frozenset[str]) -> None:
    """Raise ``TypeError`` naming the *undeclared* headers and query parameters *hook* set, if there are any."""
    if undeclared:
        msg = (
            f"{type(auth).__name__}.{hook} set {', '.join(sorted(undeclared))}, which it does not declare, so the "
            "client could not withhold it from an origin it does not trust: add it to credential_headers (a header) "
            "or credential_params (a query parameter)"
        )
        raise TypeError(msg)


async def settled(auth: Auth, hook: str, request: httpx2.Request, before: Stamped) -> httpx2.Request:
    """Return *request* framed as it goes on once *hook* ran: itself, or a copy holding a body the hook rewrote.

    *before* is :func:`stamped_names` of *request* before the hook ran. A body that was in memory is framed: its
    ``Content-Length`` is the length it sends, but on a chunked request, or for an empty body that had none. httpx2
    keeps a request's body twice, as the ``stream`` a transport sends and the ``content`` it read when the request was
    built, and a hook that rewrites the body replaces only the stream, so a body the hook rewrote goes on as a copy
    holding it as both: a hedge, a middleware or a transport that copies or reads the copy sends what the hook wrote.
    A streamed body (an upload) goes on as the hook left it, unread; the send holds it to its length. What goes on
    with a body the hook rewrote is marked (:data:`~headgate.security._credentials.BODY_STAMPED`), since that body may
    hold the credential, which the guard cannot take out of it: it goes to trusted origins only.

    :raises TypeError: when the hook set a ``Content-Length`` other than the length of the body the request sends.
    """
    _, _, framing, stream = before
    was, declared = framing[_CONTENT_LENGTH], tuple(request.headers.get_list("content-length"))
    rewritten = request.stream is not stream
    if not isinstance(stream, httpx2.ByteStream):
        if rewritten:
            _stamp(auth, hook, request)
        return request
    if not rewritten and declared == was:
        return request
    body = b"".join([chunk async for chunk in cast("httpx2.AsyncByteStream", request.stream)])
    length = str(len(body))
    if declared not in {(), was, (length,)}:
        msg = (
            f"{type(auth).__name__}.{hook} set Content-Length {', '.join(declared)}, but the body it sends is {length} "
            "bytes: leave Content-Length out, and the client sets it"
        )
        raise TypeError(msg)
    sent = request
    if rewritten:
        sent = httpx2.Request(
            request.method,
            request.url,
            headers=request.headers,
            stream=httpx2.ByteStream(body),
            extensions=request.extensions,
        )
        sent.read()
        _stamp(auth, hook, sent)
    if "transfer-encoding" not in sent.headers and declared != (length,) and (body or was):
        sent.headers["Content-Length"] = length
    return sent


async def signed(auth: SigningAuth, request: httpx2.Request, now: float) -> httpx2.Request:
    """Return a copy of *request* that *auth* signed at *now*, framed as it goes out, and mark *request* signed.

    A hop it does not sign is marked so by :func:`unsigned`.

    *request* is left as the call made it, so a retry, a hedge and a redirect send its own body and headers again, and
    nothing ``sign`` writes reaches a hop it does not sign.
    """
    try:
        _ = request.content
    except httpx2.RequestNotRead:
        # A request a middleware built over a stream: buffered, so the middleware can send it again.
        request.stream = httpx2.ByteStream(await _read(request))
        request.read()
    # Read from the stream, which a middleware may have wrapped in place (upload progress, compression), as it is sent.
    body = await _read(request)
    copy = httpx2.Request(
        request.method,
        request.url,
        headers=request.headers,
        stream=httpx2.ByteStream(body),
        extensions=request.extensions,
    )
    copy.read()
    before, origin = stamped_names(copy), httpx2.Origin(copy.url)
    if not _encodes(functools.partial(auth.sign, copy, now)):
        msg = (
            f"{type(auth).__name__}.sign wrote a value no header can carry (a character outside ASCII, the encoding "
            "httpx2 writes a str value in), which is not shown, since it may be the credential: encode it as the API "
            "asks"
        )
        raise ValueError(msg)
    refuse_undeclared(auth, "sign", copy, before)
    refuse_moved(auth, "sign", copy, origin)
    request.extensions[SIGNED_HOP] = weakref.ref(request)
    wire = await settled(auth, "sign", copy, before)
    # The request's own extensions, not a copy: the retry layer gives the call's own timeout back there once the head
    # has arrived, which a stream's later reads go by.
    wire.extensions = request.extensions
    return wire


def _encodes(write: Callable[[], None]) -> bool:
    """Run *write*, a hook writing on a request, and return ``False`` when it wrote a ``str`` httpx2 cannot encode.

    httpx2 writes a ``str`` header value as ASCII, and its ``UnicodeEncodeError`` holds the whole value, a credential:
    it is dropped here, so the caller's own error, raised outside this handler, chains nothing that holds it.
    """
    try:
        write()
    except UnicodeEncodeError:
        return False
    return True


async def _read(request: httpx2.Request) -> bytes:
    """Return the body *request*'s stream sends; one an async client cannot send raises ``TypeError``."""
    return b"".join([chunk async for chunk in cast("httpx2.AsyncByteStream", request.stream)])


def unsigned(request: httpx2.Request) -> None:
    """Mark *request* as sent unsigned: a retry is the same request, which an earlier attempt may have signed."""
    request.extensions.pop(SIGNED_HOP, None)


def _was_signed(request: httpx2.Request) -> bool:
    """Return whether the transport stack signed *request* itself, not the hop its extensions came from."""
    mark = request.extensions.get(SIGNED_HOP)
    return isinstance(mark, weakref.ref) and mark() is request


def _stamp(auth: Auth, hook: str, request: httpx2.Request) -> None:
    """Mark *request* as carrying a body *auth*'s *hook* rewrote, for the credential guard."""
    request.extensions[BODY_STAMPED] = f"{type(auth).__name__}.{hook}"


def refuse_moved(auth: Auth, hook: str, request: httpx2.Request, origin: httpx2.Origin) -> None:
    """Raise ``TypeError`` when *hook* moved *request* off *origin*, the one it was vetted for and is signed to reach.

    A signature authenticates where a request goes, and the SSRF guard vetted that origin before *hook* ran; a request
    sent elsewhere would carry the signature, and the credentials, to a host nothing checked. A URL is changed in a
    middleware, which runs before the guard.
    """
    moved = httpx2.Origin(request.url)
    if moved != origin:
        msg = (
            f"{type(auth).__name__}.{hook} moved the request from {origin_text(origin)} to {origin_text(moved)}: a "
            "signer signs the request where it goes, so change the URL in a middleware, which runs before the checks"
        )
        raise TypeError(msg)


def _carries(auth: Auth, request: httpx2.Request) -> bool:
    """Return whether *request* carries any of the headers or query parameters *auth* declares."""
    params = request.url.params
    return any(name in request.headers for name in auth.credential_headers) or any(
        name in params for name in auth.credential_params
    )


def _reached(auth: Auth, sent: httpx2.Request, answered: httpx2.Request) -> bool:
    """Return whether *answered*, the hop a response came back for, carried *auth*'s credential as *sent* did.

    *sent* is the request *auth*'s hook stamped. The credential rides in the names *auth* declares when *sent* carries
    one, and in the body the hook rewrote when it carries none: a hop that dropped the names, or the body, went out
    without it.
    """
    if _carries(auth, sent):
        return _carries(auth, answered)
    return BODY_STAMPED in answered.extensions and sends_body(answered)


def _sent_on_as_it_was(sent: httpx2.Request, answered: httpx2.Request) -> bool:
    """Return whether *answered*, the hop a 401 came back for, is *sent* or a redirect that sent it on as it was.

    httpx2 makes most requests a body-less GET on a 303 or a 302, and a POST one on a 301: the server answered *sent*
    then (a POST it may have processed), so the 401 is the call's result, and sending *sent* again would repeat what it
    did. Every other redirect keeps the method and the body, and none makes a GET anything else, so the method tells.
    """
    return answered.method == sent.method


def _takes_a_carried_credential_for_the_callers(auth: Auth) -> bool:
    """Return whether *auth* leaves alone a request already carrying a header it declares, as its caller's own.

    A static auth sets its headers by default, and a ``SigningAuth`` or a ``CachedTokenAuth`` whose ``skips`` is
    headgate's skips such a request; one that overrides ``skips``, or a flow of its own, decides for itself.
    """
    if isinstance(auth, StaticHeaderAuth):
        return True
    skips = getattr(type(auth), "skips", None)
    return any(derives_from(auth, base) and skips is base.skips for base in (SigningAuth, CachedTokenAuth))


def refuse_jar_cookie(auth: Auth | None, *, cookies: bool) -> None:
    """Refuse an *auth* that declares ``Cookie`` beside a cookie jar (``HttpOptions(cookies=True)``) and takes it.

    The jar sets ``Cookie`` on a request before the auth runs, so once a response set a cookie (a load balancer's,
    say), every request carried one, which headgate's auths take for the caller's own credential, and the auth never
    sent its own: no mint, no signature, and a 401 was not sent again. An auth that decides for itself what a carried
    cookie is (a ``skips`` of its own, or a flow of its own) is taken.

    :raises ValueError: naming the auth's class and what to write instead.
    """
    declares = auth is not None and "cookie" in {name.lower() for name in auth.credential_headers}
    if cookies and declares and _takes_a_carried_credential_for_the_callers(auth):
        kind = type(auth).__name__
        msg = (
            f"{kind} declares Cookie, which HttpOptions(cookies=True)'s jar sets on requests before {kind} runs: a "
            f"request with a stored cookie would carry it as the caller's own, so {kind} would never send its own; "
            "keep cookies=False for an auth that stamps a cookie, or, in a SigningAuth or a CachedTokenAuth, override "
            "skips to tell the jar's cookie from the caller's"
        )
        raise ValueError(msg)


def refuse_auth_headers(auth: Auth | None, headers: Iterable[str], *, option: str) -> None:
    """Refuse default *headers*, given as *option*, that name a header *auth* declares (compared case-insensitively).

    Every request would carry it before the auth ran, and a request carrying one of the auth's names is the caller's
    own credential to every auth here (:meth:`SigningAuth.skips`, a static auth's ``setdefault``), so the auth would
    never send its own and a 401 would not be re-sent. A call's own ``headers=`` still sends the caller's.

    :raises ValueError: naming *option*, the headers and the auth's class.
    """
    if auth is None:
        return
    declared = {name.lower() for name in auth.credential_headers}
    if clash := [name for name in headers if name.lower() in declared]:
        kind = type(auth).__name__
        msg = (
            f"{option} names {', '.join(clash)}, which {kind} sets: every request would carry it as the caller's own "
            f"credential, so {kind} would never send its own; leave the header to the auth, or set it on a call's "
            "headers= to send the caller's"
        )
        raise ValueError(msg)


#: The scheme :class:`BearerAuth` sends its token under.
_SCHEME: Final = "Bearer"


def _refuse_empty(auth: Auth, stamped: Mapping[str, str], what: str) -> None:
    """Refuse a static *auth* given no *what* to stamp: ``auth=None`` is the client without a credential."""
    if not stamped:
        msg = f"{type(auth).__name__} needs at least one {what} to stamp: pass auth=None for a client without a key"
        raise ValueError(msg)


def _refuse_blank(option: str, stamped: Mapping[str, str]) -> None:
    """Refuse a static auth's empty or blank value, an unset environment variable say, naming its name in *option*."""
    for name, value in stamped.items():
        if not value.strip():
            msg = f"{option} takes a value for {name!r} that is not empty or blank: is the variable holding it set?"
            raise ValueError(msg)


class StaticHeaderAuth(Auth):
    """Stamp a fixed set of headers onto every request, without overriding a header the caller set.

    Covers the static API key and static bearer cases (an ``Authorization: Bearer`` or ``x-api-key`` header). It stamps
    at least one header: a client with no key configured is built with ``auth=None``.
    """

    def __init__(self, headers: Mapping[str, str]) -> None:
        """Copy *headers*, so a later change to the caller's mapping does not reach the auth.

        :raises TypeError: for *headers* that do not map names to ``str`` values, such as a list of pairs.
        :raises ValueError: for no headers, which would stamp nothing: pass ``auth=None`` for a client without a key;
            for a header named more than once, in any case; for a name that is not an HTTP token, or a value holding
            CR, LF or NUL, which no request can carry; for an empty or blank value (an unset environment variable),
            which would send no credential, named by its header; and for ``User-Agent``, ``Content-Type``, an
            ``Accept`` header or one httpx2 sets itself (``Host``, ``Connection``, ...), never a credential.
        """
        check_default_headers("headers", headers)
        refuse_undeclarable("StaticHeaderAuth(headers=)", headers)
        _refuse_empty(self, headers, "header")
        _refuse_blank("StaticHeaderAuth(headers=)", headers)
        self._headers = dict(headers)

    @property
    @override
    def credential_headers(self) -> frozenset[str]:
        """The headers this auth stamps, lower-cased: withheld from any origin the client does not trust."""
        return frozenset(name.lower() for name in self._headers)

    @property
    @override
    def credential_params(self) -> frozenset[str]:
        """No query parameters: this auth stamps headers only."""
        return frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        """Return the headers and their values as bytes, names lower-cased: the same headers give the same bytes."""
        return _identity((name.lower(), value) for name, value in self._headers.items())

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        for key, value in self._headers.items():
            request.headers.setdefault(key, value)
        yield request


class BearerAuth(StaticHeaderAuth):
    """Send a static bearer token as ``Authorization: Bearer <token>``: the most common :class:`StaticHeaderAuth`."""

    def __init__(self, token: str) -> None:
        """Send *token* on every request to a trusted origin.

        :raises TypeError: for a *token* that is not a ``str``.
        :raises ValueError: for an empty or blank *token* (an unset environment variable, say), which would send
            ``Bearer `` alone; for one that is ``bearer``, in any case, or starts with it and whitespace, the scheme it
            adds itself; and for one with whitespace around it. No message shows the token.
        """
        check_kind("token", token, str, "the token, a str")
        stripped = token.strip()
        if not stripped:
            msg = "BearerAuth(token=) takes a token that is not empty or blank: is the variable holding it set?"
            raise ValueError(msg)
        # The scheme as a word: alone, or before whitespace; "bearertoken" is a token of its own.
        if stripped.split(maxsplit=1)[0].lower() == _SCHEME.lower():
            msg = "BearerAuth(token=) takes the token alone, without its 'Bearer' scheme, which it adds itself"
            raise ValueError(msg)
        if stripped != token:
            msg = "BearerAuth(token=) takes a token without whitespace around it: strip the value it was read from"
            raise ValueError(msg)
        check_header_value("BearerAuth(token=)", token, "Authorization")
        super().__init__({"Authorization": f"{_SCHEME} {token}"})


class QueryParamAuth(Auth):
    """Merge a fixed set of query params into the request URL, without overriding a param the caller set.

    **The key rides the URL, and URLs are not secret to observability.** A tracing integration that records the full
    request URL (OpenTelemetry's httpx instrumentation, for one) records the key in cleartext, so exclude the host of
    any client using this class from URL capture. Error messages and the HTTP cache are safe regardless: the
    well-known secret parameter names and the names given here are redacted from both. The names are registered
    process-wide, which only ever over-redacts.
    """

    def __init__(self, params: Mapping[str, str]) -> None:
        """Copy *params* and register their names as secret, for redaction from error messages and the cache.

        :raises TypeError: for *params* that do not map names to ``str`` values, such as a bare ``str``.
        :raises ValueError: for no parameters, which would stamp nothing: pass ``auth=None`` for a client without a key;
            and for an empty or blank value (an unset environment variable), which would send ``?api_key=``, named by
            its parameter.
        """
        check_str_mapping("params", params, "a mapping of parameter names to str values, such as {'api_key': key}")
        _refuse_empty(self, params, "parameter")
        _refuse_blank("QueryParamAuth(params=)", params)
        self._params = dict(params)
        register_secret_params(self._params)

    @property
    @override
    def credential_headers(self) -> frozenset[str]:
        """No headers: this auth stamps query parameters only."""
        return frozenset[str]()

    @property
    @override
    def credential_params(self) -> frozenset[str]:
        """The query parameters this auth stamps: withheld from any origin the client does not trust."""
        return frozenset(self._params)

    @override
    def credential_identity(self) -> bytes:
        """Return the parameters and their values as bytes: the same parameters give the same bytes."""
        return _identity(self._params.items())

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        existing = request.url.params
        # The query is kept as written: copy_merge_params would decode it and encode it again, which loses bytes.
        request.url = with_query_pairs(request.url, [(k, v) for k, v in self._params.items() if k not in existing])
        yield request


class SigningAuth(Auth):
    """Sign every attempt of a request with a provider's signer, and send it once more on a 401.

    For a credential that is a signature over the request itself, made fresh for every request: a JWT bound to the
    method and path, an HMAC or Ed25519 signature over a timestamp and the body. The signer is the subclass's
    :meth:`sign`; the base class runs the flow around it:

    * **Every attempt is signed afresh**, inside the retry layer. The flow marks the request as this auth's to sign,
      and the client's transport stack calls :meth:`sign` on each attempt as it leaves the rate budget: after the last
      middleware, the cache and the rate-limit wait, and before the credential guard runs again. A retry, a hedge and
      a request that queued behind the budget each carry a signature of their own, so a short-lived one (a timestamp
      checked to 30 s, a JWT of two minutes) goes stale neither across the backoff nor in the queue. A hop to an origin
      the client does not trust, a cross-origin redirect's or a call naming that origin, goes out unsigned, with the
      body it had. It signs only as
      the client's own ``auth`` under a headgate client: under a bare ``httpx2.AsyncClient``, or wrapped in another
      ``httpx2.Auth``, its requests go out unsigned and a 401 is not re-sent.
    * **An exception from** :meth:`sign` **surfaces from inside the retry layer**, as it was raised: the attempt counts
      (observers see an ``AttemptFinished`` with its type as the error), the request is not sent, and it is not
      retried. An ``httpx2.HTTPError`` or ``OSError`` is judged as a failed send instead.
    * **The body is read first**, so a signature may cover it. httpx2 honors ``requires_request_body`` only in its
      default flows, which this replaces.
    * **A request the caller signed is left alone**: :meth:`skips` returns ``True`` for one that already carries any
      of the signed headers or parameters, as an explicit header wins a clash with every auth here. Override it to
      leave other requests unsigned too, such as a provider's public reads. It is decided once per call, in the flow,
      so no attempt of a skipped request is signed.
    * **One re-send on a 401**, never a loop, signed afresh like every attempt; a second 401 reaches the caller as
      ``AuthError``. A 401 to a request sent unsigned (one :meth:`skips` passed, or a hop to an origin the client does
      not trust) is not re-sent, nor one to a redirect that changed the method (a POST a 303 made a GET): the server
      answered the call's request, so the 401 reaches the caller.

    **What it stamps is declared**, in :attr:`credential_headers` and :attr:`credential_params`, the names every
    :class:`Auth` and middleware declares with: what :meth:`sign` sets. The client withholds exactly those from an
    untrusted origin and the cache keeps them out of storage. A subclass that declares neither fails when it is defined.
    The parameters are registered as secret, so error messages redact them.

    **Its identity is the long-lived key.** :meth:`credential_identity` names the credential the signatures stand for,
    so a cache keeps one key's responses apart from another's. By default each instance is its own identity (random
    bytes drawn once); a subclass whose instances should share a cache partition when they hold the same key returns
    the key's secret material.
    """

    #: The headers :meth:`sign` sets (compared case-insensitively).
    credential_headers: ClassVar[frozenset[str]] = frozenset[str]()
    #: The query parameters :meth:`sign` sets.
    credential_params: ClassVar[frozenset[str]] = frozenset[str]()

    _identity: bytes | None = None

    def __init_subclass__(cls, **kwargs: object) -> None:
        """Refuse a concrete subclass that declares nothing it signs with, and register its parameters as secret."""
        super().__init_subclass__(**kwargs)
        _refuse_final_overrides(cls, SigningAuth, "sign and skips")
        _refuse_async_hooks(cls, SigningAuth, "sign", "skips")
        declared = _declares_names(cls)
        if not inspect.isabstract(cls) and not declared:
            msg = (
                f"{cls.__name__} must declare the headers or parameters sign() sets, in credential_headers or "
                "credential_params"
            )
            raise TypeError(msg)

    @override
    def credential_identity(self) -> bytes:
        """Return bytes naming the key this auth signs with: by default, this instance's own, drawn once."""
        if self._identity is None:
            self._identity = secrets.token_bytes(32)
        return self._identity

    @abstractmethod
    def sign(self, request: httpx2.Request, now: float) -> None:
        """Sign *request* as it stands, at *now*, replacing any signature an earlier attempt set.

        *now* is the attempt's wall-clock time in Unix seconds, read from the client's timing (its ``wall_clock``), so
        a signer whose client is built under ``TestClock.install()`` signs on the test clock: sign with it rather than
        ``time.time()``. It runs once per attempt and per redirect hop to ``base_url``'s origin or a trusted one, so it
        may run several times on one request; a hop to any other origin goes out as the call made it, unsigned.
        *request* is a copy of the hop, its body read (``request.content``): what this writes, headers and body (a
        fresh nonce in a form), goes out on that copy alone, so a retry, a hedge and a redirect hand it the request the
        call made. Set only the headers and parameters this class declares, but for ``User-Agent``, ``Content-Type``
        and the ``Accept`` headers, which are never a credential and need no declaration; leave the ones that frame
        the request (``Host``, ``Connection``, ``Content-Length``, ``Transfer-Encoding``) to httpx2. The client sets
        the ``Content-Length`` of a body this rewrites; one set here must be that body's length. Once a body is
        rewritten, ``request.stream = httpx2.ByteStream(body)``, ``request.content`` still holds the body as it was, so
        sign the bytes written ("Rewriting the body" in the auth guide,
        https://kelsayed17.github.io/headgate/auth/#rewriting-the-body).
        """

    def skips(self, request: httpx2.Request) -> bool:
        """Return whether *request* is sent unsigned: by default, one already carrying a signed header or parameter."""
        return _carries(self, request)

    @final
    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        if self.skips(request):
            yield request
            return
        # The retry layer and the 401 path re-send this request, so a streamed body is buffered before the first send.
        await request.aread()
        # The transport stack signs each attempt (see SIGNER_EXT); the flow only says who signs.
        request.extensions[SIGNER_EXT] = self
        response = yield request
        answered = response.request
        # A 401 to a hop sent unsigned (one to an origin the credential guard does not trust) judged no signature, and
        # one to a redirect that changed the method answered the call's request: neither is re-sent.
        if (
            response.status_code == httpx2.codes.UNAUTHORIZED
            and _was_signed(answered)
            and _sent_on_as_it_was(request, answered)
        ):
            await _drop_body(response)
            yield request


async def _attached[T](
    auth: CachedTokenAuth[T],
    request: httpx2.Request,
    token: T,
    call: tuple[httpx2.SyncByteStream | httpx2.AsyncByteStream, httpx2.Headers, httpx2.URL],
) -> httpx2.Request:
    """Return *request* with *token* attached, as it goes on: its body, headers and URL are first put back as *call*'s.

    A re-send after a 401 attaches to the call's own request, as the first send did, not to what that one's ``attach``
    wrote; :func:`settled` frames what it writes.

    :raises ResponseParseError: for a token ``attach`` cannot send (the default's refusal, an override's own, or a
        value outside ASCII it wrote): the flow does not cache a fresh one.
    """
    request.stream, request.headers, request.url = call[0], call[1].copy(), call[2]
    before = stamped_names(request)
    if not _encodes(functools.partial(auth.attach, request, token)):
        msg = (
            f"unusable token: {type(auth).__name__}.attach wrote a value from it that no header can carry (a "
            "character outside ASCII, the encoding httpx2 writes a str value in), so it is not kept"
        )
        raise ResponseParseError(msg, source=type(auth).__name__)
    refuse_undeclared(auth, "attach", request, before)
    return await settled(auth, "attach", request, before)


@final
@sealed("yield Minted(token, lifetime) from mint, and read its token and lifetime")
@dataclass(frozen=True, slots=True)
class Minted[TokenT]:
    """The last step of a mint flow: the credential, and how long the provider says it lives (seconds)."""

    token: TokenT
    lifetime: float

    def __post_init__(self) -> None:
        """Refuse an empty token, and a lifetime that is not a number of seconds above 0 (``math.inf`` never expires).

        A token that is not a ``str`` is left to the ``attach`` that sends it.

        :raises TypeError: for a lifetime that is not a number, a ``bool`` included.
        :raises ValueError: for an empty or blank ``str`` token (a token endpoint's empty ``access_token``), which would
            be sent as ``Bearer `` alone; and for a lifetime not above 0, NaN included.
        """
        if isinstance(self.token, str) and not self.token.strip():
            # Not "Minted(token=)": a mint's failure is redacted on its way out, which reads "token=)" as a secret.
            msg = "Minted takes a token that is not empty or blank: is the value it was read from set?"
            raise ValueError(msg)
        wanted = "the seconds the token lives, a number above 0"
        check_number("Minted(lifetime=)", self.lifetime, wanted)
        if not self.lifetime > 0:
            msg = f"Minted(lifetime=) takes {wanted} (got {self.lifetime!r})"
            raise ValueError(msg)


#: What a token type may be read as that does not say it is not text: ``Any``, and a union, which may hold ``str``.
_MAYBE_TEXT: Final = (Any, UnionType)


def _token_type(cls: type) -> object | None:
    """Return the token type *cls* binds in its own ``CachedTokenAuth[...]`` base, when it is a class other than text.

    ``None`` when *cls* binds none there, binds ``str``, or binds what may be text or is no class here (``Any``, a
    union such as ``str | None``, a type variable a subclass binds later, a ``Literal``): the default
    :meth:`~CachedTokenAuth.attach` checks the token itself then. ``Any`` and a union are classes on 3.14, so they are
    named here.
    """
    for base in cls.__dict__.get("__orig_bases__", ()):
        if get_origin(base) is CachedTokenAuth:
            (token_type,) = get_args(base)
            kind = get_origin(token_type) or token_type
            if isinstance(kind, type) and kind not in _MAYBE_TEXT and not issubclass(kind, str):
                return token_type
    return None


#: Guards every token state's table of locks: clients on several threads, each with its event loop, may share one auth.
_LOCK_TABLE_GUARD: Final = threading.Lock()


@dataclass(slots=True)
class _Flight:
    """One event loop's mints of a :class:`CachedTokenAuth`: its lock, the mints started so far, the last that failed.

    An ``asyncio.Lock`` serves the one loop it first waits on, so the calls of each loop mint one at a time behind a
    lock of their own, and count their own mints: a call that queued behind a failed mint raises that mint's error, and
    a mint on another loop (one per thread) is no mint this call waited for.
    """

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    attempts: int = 0
    minting: bool = False
    failed: _Failed | None = None


@dataclass(slots=True, kw_only=True)
class _TokenState[T]:
    """A :class:`CachedTokenAuth`'s cache: the clock its lifetimes run on, the token held, and each loop's mints.

    The token is shared by every client of the auth, on whatever loop it runs; the mints are each loop's
    (:meth:`flight`). ``identity`` is the instance's own credential identity, drawn once.
    """

    clock: Clock
    #: The ``id()`` of the auth this state belongs to: a copy of the auth shares the attribute, not the state.
    owner: int
    identity: bytes = field(default_factory=lambda: secrets.token_bytes(32))
    held: _Held[T] | None = None
    #: The mints of each event loop the auth's calls run on (see :meth:`flight`), dropped with its loop.
    flights: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Flight] = field(
        default_factory=weakref.WeakKeyDictionary
    )
    #: Whether a client fixed :attr:`clock` (:func:`hold_timing`), rather than a first call or seed.
    held_by_client: bool = False

    def flight(self) -> _Flight:
        """Return the running event loop's mints, made on the loop's first call."""
        loop = asyncio.get_running_loop()
        with _LOCK_TABLE_GUARD:
            flight = self.flights.get(loop)
            if flight is None:
                flight = self.flights[loop] = _Flight()
        return flight

    def minted(self) -> bool:
        """Return whether a mint has started on any loop: the clock the token's lifetime runs on is then fixed."""
        with _LOCK_TABLE_GUARD:
            return any(flight.attempts for flight in self.flights.values())


#: The instance attribute a :class:`CachedTokenAuth`'s :class:`_TokenState` is kept under.
_STATE: Final = "_headgate_token_state"


def _state_of[T](auth: CachedTokenAuth[T], timing: Timing | None = None) -> _TokenState[T]:
    """Return *auth*'s state, made now if it has none, on *timing*'s clock or the timing current now.

    The base class has no constructor for a subclass to forget, so the state is made on first use: when a client is
    built with the auth (:func:`hold_timing`), or at its first call or :meth:`~CachedTokenAuth.seed` if that comes
    first. A copy of the auth (``copy.copy``) starts with a state of its own: two copies sharing one cache, lock and
    identity would be one auth under two names.
    """
    state = _existing_state(auth)
    if state is not None:
        return state
    # Under the guard, so two threads that find no state make one between them, not one each.
    with _LOCK_TABLE_GUARD:
        return _existing_state(auth) or _new_state(auth, timing)


def _new_state[T](auth: CachedTokenAuth[T], timing: Timing | None) -> _TokenState[T]:
    """Give *auth* a state of its own, on *timing*'s clock or the timing current now, and return it."""
    clock = (current_timing() if timing is None else timing).clock
    state = vars(auth)[_STATE] = _TokenState[T](clock=clock, owner=id(auth))
    return state


def _existing_state[T](auth: CachedTokenAuth[T]) -> _TokenState[T] | None:
    """Return *auth*'s own state, or ``None`` when it has none yet, or holds only the state of the auth it copies."""
    state = vars(auth).get(_STATE)
    return cast("_TokenState[T]", state) if isinstance(state, _TokenState) and state.owner == id(auth) else None


def check_timing(auth: Auth | None, timing: Timing, shared: Iterable[tuple[str, Clock]] = ()) -> None:
    """Refuse a :class:`CachedTokenAuth`, or a *shared* object, that already runs on another clock than *timing*'s.

    ``Client()`` calls it before it builds anything, so a refused client leaves no ``httpx2.AsyncClient`` behind, and
    :func:`hold_timing` last, once nothing else can fail. An auth with no state yet, or whose state holds no token,
    started no mint and was given to no client, may move to *timing*. A *shared* object, named by what it was given as,
    with the clock it was built on, cannot move: a shared rate budget, breaker registry or retry budget measures
    one quota, cooldown or retry window for every client, so its clients run on the timing it was built on.

    :raises TypeError: when the auth already runs on another clock: a client was built with it on another timing, or
        it holds a token or minted on another, whose lifetime that clock measures; and when a shared object does.
    """
    for what, clock in shared:
        if clock != timing.clock:
            msg = (
                f"the {what} runs on another timing than this client is built on, so the two would measure one quota "
                "or cooldown on two clocks: build it inside the same timing_override() or TestClock.install() block "
                "as its clients"
            )
            raise TypeError(msg)
    state = _existing_state(cast("CachedTokenAuth[object]", auth)) if derives_from(auth, CachedTokenAuth) else None
    if state is None or state.clock == timing.clock:
        return
    if state.held_by_client or state.held is not None or state.minted():
        msg = (
            f"{type(auth).__name__} already runs its token lifetimes on another timing, which a client built with "
            "it or the token it holds was measured on: build all of its clients under one timing (one "
            "TestClock.install() block), and seed it inside the same block"
        )
        raise TypeError(msg)


def hold_timing(auth: Auth | None, timing: Timing) -> None:
    """Have a :class:`CachedTokenAuth` given to a client run its token lifetimes on the client's *timing*.

    A client is built inside ``TestClock.install()`` and may be called after the block, so its auth's clock is fixed
    when the client is built. :func:`check_timing` refused, before the client was built, an auth this would move off
    another clock it already runs on.
    """
    if derives_from(auth, CachedTokenAuth):
        state = _state_of(cast("CachedTokenAuth[object]", auth), timing)
        state.clock = timing.clock
        state.held_by_client = True


def _check_margin(cls: type[CachedTokenAuth[Any]]) -> None:
    """Refuse a ``refresh_margin`` that is not a finite number of seconds, 0 or more, naming *cls*.

    :raises TypeError: for a margin that is not a number, a ``bool`` included.
    :raises ValueError: for a negative, NaN or infinite one.
    """
    option = f"{cls.__name__}.refresh_margin"
    wanted = "the seconds before expiry to refresh, a finite number of 0 or more"
    check_number(option, cls.refresh_margin, wanted)
    if not 0 <= cls.refresh_margin < math.inf:
        msg = f"{option} takes {wanted} (got {cls.refresh_margin!r})"
        raise ValueError(msg)


class CachedTokenAuth[TokenT = str](Auth):
    """Bearer auth for providers that mint a short-lived token over the network.

    The token comes from an endpoint, so it is cached, refreshed before it expires, and refreshed again if it is
    rejected early. A subclass gets three behaviors:

    * **A lock-guarded mint.** httpx2 runs requests concurrently, so an unguarded refresh would let N in-flight
      requests each fire their own token mint. The lock is the running event loop's own, so one auth may serve
      clients on several loops (one per thread): each loop's requests wait for one mint, and the loops mint apart.
    * **An expiry margin.** The token is re-minted ``refresh_margin`` before it expires (at half-life when the
      lifetime is shorter than twice the margin), because a token that expires mid-flight fails a request that may be
      a write that cannot be repeated.
    * **One forced re-mint on a 401**, never a loop, for a token revoked server-side before its stated lifetime, and
      none for a token minted in the last 60 seconds. A 401 on a token that new is a permissions
      problem, not staleness, and re-minting cannot fix it: a gateway that rejects valid tokens (a revoked scope, a
      changed entitlement) costs at most one mint per window, and the 401 reaches the caller as the ``AuthError`` it
      is. A 401 to a request sent without the token (withheld from an origin the client does not trust) rejects
      nothing, so it neither mints nor re-sends. The re-sent 401's body is dropped unread. Under a headgate client the
      call's body is not buffered for the re-send: a body that cannot be sent twice (a one-shot stream) is not re-sent,
      its 401 reaches the caller, and the rejected token is dropped so the next call mints. Nor is a 401 to a redirect
      that changed the method (a POST a 303 made a GET) re-sent, since the server answered the call's request, and its
      token is dropped too; so is a rejected token whose re-mint gave none, failed or cut short (the deadline, a
      cancellation).

    The mint itself is the subclass's, because that is where providers differ (form-encoded or JSON, a separate
    sign-in host, their own field names). It supplies :meth:`mint`, an async generator that yields the requests the
    mint needs, so they travel through the owning client's own stack (its transport, rate budget, retries and error
    mapping, and a test's ``fake_network``), each a request of its own (:meth:`Auth.own_request`) the auth marks
    itself, and ends by yielding :class:`Minted`. A hop is trusted at the origin it is addressed to, for what the mint
    put on it, with no declaration (:attr:`Auth.own_request_origins` is for a flow's own requests), and a redirect off
    that origin is refused, a trusted one's included, so a mint takes its token host from configuration, never from
    the call's URL, which a server may have named (a next page on another origin). What a hop copied of the call's
    credentials (its ``Authorization``, its ``Cookie``) is withheld at an untrusted token host. A mint
    that makes no request of its own (a vendor SDK's call) yields only the :class:`Minted`. Whatever a mint sends,
    its hops or a vendor SDK's request, a ``CassetteFilter`` keeps out of its cassettes. A subclass without one cannot
    be built.

    Two more hooks let a
    credential that is not an ``Authorization`` bearer ride the same cache: :meth:`attach` (how a token is put on a
    request) and :meth:`skips` (a request that needs none). ``TokenT`` is the credential's type, ``str`` for every
    bearer; a subclass whose token is of another type overrides :meth:`attach`, or its definition fails (or, when the
    type is bound further down, as ``class Mid[T](CachedTokenAuth[T])``, its first call). :meth:`seed` caches a token
    obtained elsewhere.

    **It has no constructor to call.** The cache and its locks are made on first use, so a subclass's ``__init__`` sets
    only its own state. A token's lifetime runs on the timing of the clients built with the auth
    (:func:`headgate.timing.current_timing` when each is built), so one given to a client built inside
    ``TestClock.install()`` expires on the test clock. Its clients share that one timing: a client built on another,
    or on another than a token was seeded or minted on, raises ``TypeError`` before it builds anything. A copy
    (``copy.copy``, ``copy.deepcopy``) starts with an empty cache of its own, and a pickle holds no token.

    **What it stamps is declared**, in :attr:`credential_headers` and :attr:`credential_params`, the names every
    :class:`Auth` and middleware declares with: the headers :meth:`attach` sets (``authorization`` by default) and the
    query parameters (none by default, ``access_token`` for a provider that takes the token in the query). The client
    withholds exactly those from an untrusted origin, and the parameters are registered as secret, so error messages
    redact them. A subclass that overrides :meth:`attach` must declare them again, on that class or one below it, not
    both empty, or the class definition fails: an undeclared credential would follow a request anywhere.

    **Its identity is the long-lived credential, not the token.** :meth:`credential_identity` names what the minted
    tokens stand for, so a cache keeps one credential's responses apart from another's across token refreshes. The base
    class cannot see the credential a subclass mints with, so by default each instance is its own identity (random
    bytes drawn once): never shared, which is safe, but two instances holding the same credential share nothing either.
    A subclass that wants them to overrides :meth:`credential_identity` to return its long-lived secret material (the
    API key, or client id and secret), never the short-lived token.

    The hops a :meth:`mint` yields are addressed by the subclass's own code, so each may carry credentials to the
    origin it names, and the redirects it is answered with stay pinned to that origin: one to another origin is refused
    as ``ForbiddenDestinationError`` rather than followed, since the hop's own headers and body may carry the long-lived
    credential (see :mod:`headgate.security`).

    **Every hop counts toward** ``HttpOptions.max_redirects``. httpx2 keeps one history per logical request, and puts
    each response an auth flow answers with in it beside the redirects, so a mint of *n* hops (and the response a 401
    re-mint answers) uses *n* of the call's redirect allowance. A client whose mint makes several hops, or whose
    endpoints redirect too, raises ``max_redirects`` to cover both; past it the call raises ``TransportError``
    ("Exceeded maximum allowed redirects").

    The lock is held while a mint flow's requests are in flight, so requests on its loop that need a token wait for the
    mint to finish or fail, bounded by the hop's timeouts (the call's, unless the hop sets its own) and the call's
    deadline.
    Closing the flow (an error, or the caller's cancellation) releases it. **A mint that fails fails every request that
    waited for it**, each with a copy of its ``ClientError``, instead of each minting again in turn; a request that
    starts after the failure mints afresh. **A refresh that fails inside the margin** sends the held token instead,
    since it has not expired, and so do the requests that waited for that refresh. A hop's network failure is raised
    by httpx2 outside the flow, so it is neither shared nor answered with the held token.

    **A failed mint is reported as the token endpoint's failure**, never the API call's: an exception the mint code
    raises (a ``ConnectError`` from a vendor SDK, a ``raise_for_status()``, an unreadable token response) becomes the
    ``ClientError`` it means, named for this auth class and the token endpoint. It is raised without a cause, since the
    original's message may carry the token URL's secrets, and a note names the original by its type and its message,
    redacted. It is raised from the auth flow, so the API host's circuit breaker records nothing for it. A hop
    :meth:`mint` yields travels the owning client's stack; a network failure there is reported as the token endpoint's
    too, as ``TransportError`` naming this auth class and the hop's endpoint, and reading its response (bounded at
    1 MiB) fails through the same mapping, so a body that is too large is ``ResponseTooLargeError`` and a dropped
    connection ``TransportError``.
    """

    #: The headers :meth:`attach` sets (compared case-insensitively). A subclass whose :meth:`attach` sets others
    #: declares them here.
    credential_headers: ClassVar[frozenset[str]] = frozenset({"authorization"})
    #: The query parameters :meth:`attach` sets. A subclass whose :meth:`attach` puts the token in the query declares
    #: them here.
    credential_params: ClassVar[frozenset[str]] = frozenset[str]()

    #: Seconds before a token expires that it is re-minted, at half its life when that is shorter. A subclass sets its
    #: own as a class attribute, checked when the class is defined (:func:`_check_margin`), and as each call starts and
    #: at :meth:`seed`, where one an instance set is refused.
    refresh_margin: ClassVar[float] = 120.0

    # -- Subclass contract ---------------------------------------------------

    def __init_subclass__(cls, **kwargs: object) -> None:
        """Refuse a subclass with no mint, or whose :meth:`attach` sets a credential it has not declared.

        When a subclass overrides :meth:`attach`, that class or one below it must declare :attr:`credential_headers` or
        :attr:`credential_params`, not both empty; when it keeps the default, :attr:`credential_headers` must name
        ``authorization``. Its parameters are registered as secret, and its
        :attr:`refresh_margin` is checked.
        """
        super().__init_subclass__(**kwargs)
        _refuse_final_overrides(cls, CachedTokenAuth, "mint, attach and skips")
        _refuse_async_hooks(cls, CachedTokenAuth, "attach", "skips")
        _check_mint(cls)
        declared = _declares_names(cls)
        _check_margin(cls)
        mro = cls.__mro__
        attaching = next(klass for klass in mro if "attach" in vars(klass))
        # The default attach sets Authorization, and a 401 re-mints only for a request that carried a declared name.
        if attaching is CachedTokenAuth and "authorization" not in {name.lower() for name in cls.credential_headers}:
            msg = (
                f"{cls.__name__} keeps the default attach, which sets Authorization, so credential_headers must name "
                f"authorization (got {sorted(cls.credential_headers)}): add it, or override attach to put the token "
                "where the declaration says"
            )
            raise TypeError(msg)
        below = [vars(klass) for klass in mro[: mro.index(attaching) + 1]]
        redeclared = any(name in names for names in below for name in _DECLARATIONS)
        if not (redeclared and declared):
            msg = (
                f"{cls.__name__} overrides attach, so it must declare what attach sets in credential_headers or "
                "credential_params"
            )
            raise TypeError(msg)
        token_type = _token_type(cls)
        if token_type is not None and attaching is CachedTokenAuth:
            msg = (
                f"{cls.__name__} holds a {type_text(token_type)} token, so it must override attach: the default sends "
                "a str as Authorization: Bearer"
            )
            raise TypeError(msg)

    # -- What it stamps -------------------------------------------------------

    @override
    def credential_identity(self) -> bytes:
        """Return bytes naming the long-lived credential this auth mints with: by default, this instance's own.

        A subclass whose instances should share a cache partition when they hold the same credential returns that
        credential's secret material here, never the short-lived token, which changes on every refresh.
        """
        return self.__state.identity

    @property
    def __state(self) -> _TokenState[TokenT]:
        """The token cache and its lock, made on first use (see :func:`_state_of`)."""
        return _state_of(self)

    @override
    def __getstate__(self) -> dict[str, object]:
        """Return what a copy or a pickle takes: the instance's attributes, but not its token state.

        A copy starts with an empty cache of its own anyway; the state holds each event loop's mints, which no pickle
        can hold, and the token, which no pickle should.
        """
        # shortcut: a subclass's __slots__ values are left out too; read object.__getstate__'s pair once one has them.
        return {name: value for name, value in vars(self).items() if name != _STATE}

    @abstractmethod
    def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[TokenT], httpx2.Response]:
        """Mint a token: yield each request the mint needs, and end by yielding :class:`Minted`.

        Write it as an ``async def`` that yields: a step that is neither a request nor a :class:`Minted` raises
        ``TypeError``. Each request is sent as it is, not joined onto ``base_url``, so its URL is absolute (a relative
        one raises ``ValueError``); it travels the owning client's stack, and its response is sent back in already read
        (up to 1 MiB), so ``.content`` and ``.json()`` work on it. A hop that sets no ``timeout`` extension is sent with
        the call's timeouts, and every hop's timeouts are cut to what the call's deadline leaves; one that sets no
        ``User-Agent`` is sent with the call's, the client's. A mint with no request of its own yields only the
        :class:`Minted`. *request* is the call that needs the credential, for a hop that wants another of its
        extensions; one built with them all is still the hop's own, sent outside the call, under the client's retry
        policy, its sends none of the call's. Called with its event loop's lock held, so an implementation need not
        guard against concurrent mints on one loop; an auth shared by clients on several loops (threads) may mint on
        two at once. ``Minted`` refuses an empty or blank ``str`` token, and a lifetime that is no number above 0 (an
        ``expires_in`` of ``null``, say), which fails the mint as an unreadable token response (``ResponseParseError``)
        naming the hop it was read from. A mint whose provider may rotate its long-lived credential calls
        :meth:`reject_credential_rotation` with the returned value.
        """

    def attach(self, request: httpx2.Request, token: TokenT) -> None:
        """Put *token* on *request*: the re-send after a 401 calls this a second time, on the call's own body again.

        An override declares the headers it sets in :attr:`credential_headers`. The default sends a ``str`` token as
        ``Authorization: Bearer <token>``, and raises ``TypeError`` for any other, before setting anything: a token of
        another type is attached by an override. A ``str`` token no header can carry (a character outside ASCII, a line
        break) is not kept, and the call raises :class:`~headgate.errors.ResponseParseError` as an unusable token,
        without it, as do the calls waiting on its mint. One that puts the token in the body leaves its
        ``Content-Length`` to the client, and that body goes to a trusted origin only: a hop to another that would carry
        it raises :class:`~headgate.errors.ForbiddenDestinationError` before it is sent.
        """
        if not isinstance(token, str):
            msg = (
                f"{type(self).__name__} holds a {type(token).__name__} token, which the default attach cannot send "
                "as Authorization: Bearer: override attach to put it on the request"
            )
            raise TypeError(msg)
        if not sendable_header_value(token):
            msg = (
                "unusable token: it holds a character no header can carry (one outside ASCII, or a line break), so it "
                "is not kept"
            )
            raise ResponseParseError(msg, source=type(self).__name__)
        request.headers["Authorization"] = f"Bearer {token}"

    def skips(self, request: httpx2.Request) -> bool:
        """Return whether *request* needs no credential from this auth: by default, one carrying its token's name."""
        return _carries(self, request)

    @final
    def reject_credential_rotation(self, returned: str | None, configured: str, *, setting: str) -> None:
        """Raise ``ClientConfigurationError`` when a token endpoint returns a replacement for the configured credential.

        When a token endpoint returns a replacement for the credential used to call it, the configured one is dead and
        the replacement exists only in this response. An in-memory cache cannot persist it, so the only safe answer is
        to fail on the first mint and say why: discarding the replacement silently buys one working call, then an
        opaque ``400`` once the access token expires. An absent or empty *returned*, or one equal to *configured*, is
        benign and common. *setting* names where the operator configured the credential, for the error message, which
        is named for this auth class, as every mint failure is.

        :raises TypeError: for a *returned* that is neither a ``str`` nor ``None``, or a *configured* that is not a
            ``str``, naming both kinds: ``b"key"`` never equals ``"key"``, so it would read as a rotated credential.
        """
        provider = type(self).__name__
        if not (isinstance(configured, str) and isinstance(returned, str | None)):
            msg = (
                f"returned= and configured= take the two credentials as str, to compare them (got {named(returned)} "
                f"against {named(configured)}): pass each as text, decoding one read as bytes"
            )
            raise TypeError(msg)
        if returned is None or returned in {"", configured}:
            return
        msg = (
            f"{provider}'s token endpoint returned a new long-lived credential, which means this key is configured for "
            f"rotating credentials. This client cannot use that: the replacement would have to be persisted durably on "
            f"every mint, and the configured {setting} is now dead. Re-authorize with a non-rotating key and set "
            f"{setting} to the new value."
        )
        raise ClientConfigurationError(msg, source=provider)

    # -- Cache ---------------------------------------------------------------

    def seed(self, minted: Minted[TokenT]) -> None:
        """Cache *minted*, a token obtained outside this auth with its lifetime left to live, in seconds.

        For a token restored from storage, or a test's fixed bearer. Its age is unknown, so it never counts as fresh:
        a 401 on it re-mints.

        :raises TypeError: for a *minted* that is not a :class:`Minted`, such as the token alone, and for a
            :attr:`refresh_margin` this instance set, or a class's that is not a number.
        :raises ValueError: for a class's :attr:`refresh_margin` that is negative, NaN or infinite.
        """
        check_kind("minted", minted, Minted, "a Minted(token, lifetime)")
        self._check_own_margin()
        self._cache(minted.token, minted.lifetime, minted_at=-math.inf)

    def _check_own_margin(self) -> None:
        """Refuse a ``refresh_margin`` this instance set, which is never read, and a class's that is no margin.

        Checked as each call starts and at :meth:`seed`, before a token is minted or cached, since the class's may have
        been assigned after the class was defined.

        :raises TypeError: for a margin this instance set, or a class's that is not a number.
        :raises ValueError: for a class's that is negative, NaN or infinite.
        """
        kind = type(self)
        if "refresh_margin" in vars(self):
            msg = (
                f"{kind.__name__}.refresh_margin is read from the class, so a margin an instance sets would never be "
                "read: set it on the class, as refresh_margin: ClassVar = 30.0, or refresh_margin = 30.0 in the class "
                "body"
            )
            raise TypeError(msg)
        _check_margin(kind)

    def _cache(self, token: TokenT, lifetime: float, *, minted_at: float) -> None:
        # The margin is the class's, which _check_own_margin checked as the call started.
        kind = type(self)
        # A lifetime at or under the margin would read as due the moment it was cached, so every request would mint
        # again: refresh at half-life instead.
        margin = min(kind.refresh_margin, lifetime / 2)
        now = self.__state.clock()
        self.__state.held = _Held(
            token=token, minted_at=minted_at, due_at=now + lifetime - margin, expires_at=now + lifetime
        )

    def _usable(self, rejected: TokenT | None) -> TokenT | None:
        """Return the cached token unless it is absent, the one a 401 just rejected, or within the refresh margin."""
        held = self.__state.held
        if held is not None and held.token != rejected and self.__state.clock() < held.due_at:
            return held.token
        return None

    def _unexpired(self, rejected: TokenT | None) -> TokenT | None:
        """Return the cached token while it has not expired, unless it is the one a 401 just rejected.

        A refresh inside the margin that fails falls back to it: it still carries the authority it was minted with.
        """
        held = self.__state.held
        if held is not None and held.token != rejected and self.__state.clock() < held.expires_at:
            return held.token
        return None

    def _forget(self, token: TokenT) -> None:
        """Drop *token* from the cache if it is still the cached one, so the next call mints."""
        if self.__state.held is not None and self.__state.held.token == token:
            self.__state.held = None

    def _is_fresh(self, token: TokenT) -> bool:
        """Return whether *token* is still the cached one and was minted within :data:`FRESH_TOKEN_S`.

        A rejected token that is no longer cached was already replaced by another request, so the replacement is worth
        a retry, and the cache hands it over without minting.
        """
        held = self.__state.held
        return held is not None and token == held.token and self.__state.clock() - held.minted_at < FRESH_TOKEN_S

    async def _mint_step[T](self, step: Awaitable[T], reading: httpx2.Request | None = None) -> T:
        """Await a *step* of the mint, raising a failure in it as the ``ClientError`` it means.

        *reading* is the hop whose response the step reads, which an unreadable token response is named for. The mapped
        error is raised outside the ``except`` block, with no cause: the original's message (httpx2's names the URL as
        sent) may carry the token URL's secrets, and a traceback prints the whole chain. A note names the original by
        its type and redacted message instead.
        """
        try:
            return await step
        except Exception as exc:
            mapped = mint_error(exc, source=type(self).__name__, reading=reading)
            if mapped is exc:
                raise
            detail = " ".join(redact_secrets(str(exc)).split())
            mapped.add_note(f"from {type(exc).__name__}: {shorten(detail)}" if detail else f"from {type(exc).__name__}")
        raise mapped

    @final
    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        if self.skips(request):
            yield request
            return

        self._check_own_margin()
        context = CallContext.find(request)
        await _buffer_unless_headgate(request, context)
        # The call's own body, headers and URL, which each round's attach starts from, not what an earlier one wrote.
        call = request.stream, request.headers.copy(), request.url
        # The token a 401 came back for, rather than a "force" flag: each waiter on the lock re-checks the cache
        # against the token it was rejected for, so concurrent 401s share the first replacement instead of each minting.
        rejected: TokenT | None = None
        while True:
            mark_minting(context, minting=True)
            flight = self.__state.flight()
            # The mint this call waits behind: the one in flight on its loop, or else the next to start.
            behind = flight.attempts if flight.minting else flight.attempts + 1
            sent: httpx2.Request | None = None
            async with flight.lock:
                token = self._held_or_shared(flight, rejected, behind)
                if token is None:
                    flight.attempts += 1
                    flight.minting = True
                    try:
                        # Only this generator can yield to the client, so it drives the mint flow: httpx2 sends each
                        # request the mint yields and hands its response back in. Whatever the mint sends goes out
                        # marked as a mint's, its hops and a vendor SDK's request of its own alike.
                        with AUTH_SENDING.set(Sender.MINT):
                            mint = self.mint(request)
                            try:
                                step = await self._mint_step(anext(mint))
                                while not isinstance(step, Minted):
                                    hop_response = yield _prepare_hop(
                                        step, request, type(self).__name__, credentials=_the_calls_credentials(self)
                                    )
                                    hop_response = await self._mint_step(_read_hop(hop_response, type(self).__name__))
                                    step = await self._mint_step(mint.asend(hop_response), hop_response.request)
                            except StopAsyncIteration:
                                msg = f"{type(self).__name__}.mint ended without yielding Minted"
                                raise RuntimeError(msg) from None
                            finally:
                                await mint.aclose()
                    except ClientError as exc:
                        token = self._after_failed_mint(flight, exc, rejected)
                    else:
                        token, sent = await self._first_attach(flight, request, step, call, rejected)
                    finally:
                        self._mint_ended(flight, rejected, minted=sent is not None)
            mark_minting(context, minting=False)
            if sent is None:
                sent = await self._attach_held(request, token, call)
            response = yield sent
            # ``rejected`` is set only after the first 401, so this re-sends at most once. A 401 to a request the token
            # never reached (the credential guard withheld it from an untrusted origin, or httpx2 from a cross-origin
            # redirect) judged no token, so it rejects none.
            if not await self._re_sends(response, sent, token, rejected, context):
                return
            rejected = token

    async def _first_attach(
        self,
        flight: _Flight,
        request: httpx2.Request,
        minted: Minted[TokenT],
        call: tuple[httpx2.SyncByteStream | httpx2.AsyncByteStream, httpx2.Headers, httpx2.URL],
        rejected: TokenT | None,
    ) -> tuple[TokenT, httpx2.Request | None]:
        """Attach the *minted* token under the mint lock, caching it unless ``attach`` cannot send it.

        Return the token the call goes on with, and the request it goes on as: ``None`` for the held token a failed
        mint falls back to, which is attached outside the lock. A token ``attach`` cannot send (``ResponseParseError``)
        fails the calls waiting on this mint as a failed mint does, rather than each minting again in turn, and is not
        cached. Any other error is ``attach``'s own (a header it does not declare): the token is cached all the same,
        so every later call meets that error without minting.
        """
        unusable = False
        try:
            return minted.token, await _attached(self, request, minted.token, call)
        except ClientError as exc:
            unusable = True
            return self._after_failed_mint(flight, exc, rejected), None
        finally:
            if not unusable:
                flight.failed = None
                self._cache(minted.token, minted.lifetime, minted_at=self.__state.clock())

    async def _attach_held(
        self,
        request: httpx2.Request,
        token: TokenT,
        call: tuple[httpx2.SyncByteStream | httpx2.AsyncByteStream, httpx2.Headers, httpx2.URL],
    ) -> httpx2.Request:
        """Return *request* with the held *token* attached (:func:`_attached`), dropping a token ``attach`` cannot send.

        A seeded token was never attached under the mint lock, and an override may refuse a token for one request.
        """
        try:
            return await _attached(self, request, token, call)
        except ResponseParseError:
            self._forget(token)
            raise

    def _held_or_shared(self, flight: _Flight, rejected: TokenT | None, behind: int) -> TokenT | None:
        """Return the cached token a call uses, or what the failed mint it waited behind leaves it; ``None`` to mint."""
        token = self._usable(rejected)
        return token if token is not None else self._after_failed_wait(flight, rejected, behind)

    def _after_failed_wait(self, flight: _Flight, rejected: TokenT | None, behind: int) -> TokenT | None:
        """Return the token a call that waited behind *flight*'s mint number *behind* uses, or ``None`` to mint itself.

        When that mint failed, its error is this call's answer too (raised as a copy), unless the held token has not
        expired yet: then that token is used, as it is by the call whose mint failed.
        """
        failed = flight.failed
        if failed is None or failed.attempt < behind:
            return None
        token = self._unexpired(rejected)
        if token is None:
            raise failed.raised()
        return token

    def _mint_ended(self, flight: _Flight, rejected: TokenT | None, *, minted: bool) -> None:
        """Mark *flight*'s mint over, and drop the token a 401 *rejected* unless the mint gave the call one to send.

        A re-mint gives none when it fails, and when it is cut short (the call's deadline, a cancellation, a hop's
        network failure, which httpx2 raises outside the flow): either way a call that starts later mints first,
        rather than send the refused token again.
        """
        flight.minting = False
        if rejected is not None and not minted:
            self._forget(rejected)

    def _after_failed_mint(self, flight: _Flight, error: ClientError, rejected: TokenT | None) -> TokenT:
        """Record *error* for the calls waiting behind *flight*'s mint, and return the held token if it has not expired.

        :raises ClientError: *error*, when there is no such token.
        """
        flight.failed = _Failed(flight.attempts, _copied(error))
        token = self._unexpired(rejected)
        if token is None:
            raise error
        return token

    async def _re_sends(
        self,
        response: httpx2.Response,
        sent: httpx2.Request,
        token: TokenT,
        rejected: TokenT | None,
        context: CallContext | None,
    ) -> bool:
        """Return whether the flow re-sends its request after *response*, the answer to *sent*, carrying *token*.

        Only a first 401 that rejected a long-held token is re-sent (see the class docstring), and only a request that
        can be sent again: a one-shot stream's 401, and one a redirect that changed the method got (a 303's GET, whose
        server answered the call's request), reach the caller, and the token is dropped so the next call mints afresh.
        A re-sent 401's body is dropped unread.
        """
        answered = response.request
        if (
            response.status_code != httpx2.codes.UNAUTHORIZED
            or rejected is not None
            or not _reached(self, sent, answered)
            or self._is_fresh(token)
        ):
            return False
        if (context is not None and context.get(REPLAYABLE_BODY) is False) or not _sent_on_as_it_was(sent, answered):
            self._forget(token)
            return False
        await _drop_body(response)
        return True
