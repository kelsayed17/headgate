# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Keeping credentials out of the cache, and each credential's entries to itself.

hishel persists the request it is handed with every entry (URL and headers) and finds a hit by hashing and comparing
that URL. So the cache layer hands hishel a view of the request, :meth:`CredentialScope.view`, and restores the real one
below hishel for the network:

* **Nothing credential-bearing is stored.** The view drops ``Authorization``, ``Proxy-Authorization``, ``Cookie``,
  every header and query parameter the client's auth (a :class:`~headgate.Auth`) or middleware
  (:class:`~headgate.security.CredentialCarrier`) declares, every query parameter :func:`~headgate._url.is_secret_param`
  names, and the URL's userinfo. Every header it keeps carries a keyed digest in place of its value, so a credential in
  a header nothing declares (a client-wide or a per-call one) is not stored either, while the
  cache layer's ``Vary`` matching, which compares a stored value with a new one, still works.
* **What was dropped decides the partition.** Under :attr:`Partition.CREDENTIAL <headgate.cache.Partition.CREDENTIAL>`
  the view's URL carries a partition label in its fragment: an HMAC-SHA256, under a key drawn at random once per
  process, of the auth's class and :meth:`~headgate.security.CredentialStamper.credential_identity`, of the value of
  every dropped credential the auth did not declare (a middleware's, a caller's own ``Authorization`` header, a
  cookie, an ``api_key`` in the URL), and of the value of every header the client sets on all its requests
  (``HttpOptions.headers``, where a static key is often configured) or a view sets on all of its
  (``with_options(headers=...)``, often one tenant's key). Two requests with different credentials therefore
  never share an entry, and the label can be neither reversed nor compared with another process's (but one forked
  after the import, which shares the key and so finds the entries of a credential told by its value). A request
  with no credential at all gets no label, so anonymous entries are the same namespace
  :attr:`Partition.SHARED <headgate.cache.Partition.SHARED>` uses.
* **A secret-named parameter still names a resource.** Under either partition, a dropped query parameter the auth did
  not declare labels the view by its value: ``key`` and ``session`` are well-known secret names, but
  ``/config?key=theme`` and ``?key=locale`` are different resources, which would otherwise share one entry.

The label rides the fragment because a fragment is never sent, and leaves the host, path and query a filter reads
untouched. The auth's own credential is represented by its identity rather than by the header value it stamps, so a
re-minted bearer token keeps its entries; a middleware that is a ``CredentialStamper`` too is represented by its
identity the same way, so a signer whose signature changes on every request still finds its entries. A call that sets
the auth's own header or parameter itself (``headers=``, ``params=``), which the auth then leaves alone, is labeled by
the value it sent as well: the client's auth is wrapped by :func:`mark_caller_credentials`, which records on the
request, before the auth runs, which of its declared names the call set. A header nothing declares and neither the
client nor the call's view sets on all its requests (one call's ``X-Api-Key``) labels nothing: only a response's
``Vary`` tells such requests apart.

The key is drawn when headgate is imported, and every header a stored request keeps is a digest under it, ``Accept``
included, which every lookup compares: no entry in a persistent storage is found again after a restart, and each
expires by its TTL. Processes forked after the import share the key, and so find each other's
entries: of a credential told by its value (a static key's) whenever their clients were built, unguarded or with the
default guard; and of an auth that is its own identity (a ``CachedTokenAuth``'s or a ``SigningAuth``'s by default)
only when that identity was drawn before the fork, which a client with a cache built on it does (and, for a
``CachedTokenAuth``, any use of it).
"""

import functools
import hashlib
import hmac
import secrets
import sys
import threading
import weakref
from collections.abc import Buffer
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, NoReturn, override

import httpx2

from headgate._auth import (
    _MINT_HOPS,
    AUTH_SENDING,
    CallAnswerError,
    Stamped,
    _prepare_hop,
    _read_hop,
    flow_name,
    mark_minting,
    mark_raised_by_the_flow,
    refuse_names,
    refuse_undeclared,
    ships_its_flow,
    stamped_names,
)
from headgate._core import (
    EXPLICIT_HEADERS,
    UNDECLARABLE,
    CallContext,
    CredentialCarrier,
    CredentialStamper,
    ExplicitHeaders,
    named,
    origin_text,
)
from headgate._url import is_secret_param, query_pairs, with_query_pairs, without_query_names
from headgate.cache._policy import Partition
from headgate.security._addresses import deciders, forbidden_reason
from headgate.security._credentials import AUTH_HOP, BODY_STAMPED, Sender

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterable

    from headgate._auth import Auth
    from headgate.cache._policy import HttpCache

__all__ = [
    "ALWAYS_SECRET_HEADERS",
    "CALLER_CREDENTIALS",
    "CallerCredentials",
    "CredentialScope",
    "credential_scope",
    "mark_caller_credentials",
]

#: Headers that carry a credential whatever set them; never stored. Lower case.
ALWAYS_SECRET_HEADERS: Final = frozenset({"authorization", "proxy-authorization", "cookie"})

#: The key of partition labels and header digests, random: neither is reversible, nor comparable with another process's,
#: except one forked from this process after the import, which shares the key and so the labels of a credential's value.
_PARTITION_KEY: Final = secrets.token_bytes(32)

#: The fragment prefix that marks a partition label in the URL hishel stores.
_LABEL_PREFIX: Final = "headgate-partition-"

#: The request extension holding the :class:`CallerCredentials` of a request: which of the auth's declared credentials
#: the call set itself. httpx2 hands a request's extensions to the redirects that follow it.
CALLER_CREDENTIALS: Final = "headgate.caller_credentials"


@dataclass(frozen=True, slots=True)
class CallerCredentials:
    """The headers (lower case) and query parameters the auth declares that a call set itself, before the auth ran."""

    headers: frozenset[str]
    params: frozenset[str]


#: What a request that no :func:`mark_caller_credentials` auth ran on set itself, as far as the view knows: nothing.
_NOTHING_SET: Final = CallerCredentials(frozenset(), frozenset())


class _CallerMarking(httpx2.Auth):
    """Mark each request with the :class:`CallerCredentials` it carries, then run the auth's flow, held to its rules.

    Each request the flow yields is the call's when it carries the call's context (the request the flow was handed, one
    built with ``extensions=request.extensions``, a redirect's hop httpx2 built from one), the auth's own when the flow
    marked it (``Auth.own_request``) or a ``CachedTokenAuth`` marked it as its mint's hop, whichever flow yields it,
    and refused with ``TypeError`` before it is sent otherwise (see :class:`_Flow`).

    A request of the call's is held to what the auth declares, as a ``sign``'s and an ``attach``'s is: the guard
    takes only declared names off a hop to an untrusted origin, so an undeclared one (a typo) would follow a redirect
    or a next page anywhere. One the flow built in the call's place may carry the call's names, and frames itself. The
    flow answers only for what it set while it held the request: what the send changed on one it sends again (a
    middleware's header, the guard's ``Host`` for another origin) is not its own. The headers the guard withholds from
    every untrusted origin, whatever an auth declares (:data:`ALWAYS_SECRET_HEADERS`), need no declaration: httpx2's
    ``DigestAuth`` sends back the cookies a 401 sets. The names are the ones the guard read when the client was built.
    A body the flow wrote on a request of the call's is marked, as an ``attach``'s is
    (:data:`~headgate.security._credentials.BODY_STAMPED`), so it goes to a trusted origin only. An own request is
    held to none of the declarations: the guard trusts it at the origin it is addressed to, for what the flow put on
    it, so it may carry none of the call's credentials there unless the client trusts that origin with them
    (:meth:`_refuse_copied`).

    Once a redirect that changed the call's method (a POST a 303 made a GET) carried the call's request to an answer,
    of any status, the server answered the call, and the call goes on as that redirected request: the flow yielding
    the call's own request again (the object, or one built with its extensions, with its method and URL) sends in its
    place a new copy of the last request of the call's the server answered, as it was sent, carrying the credential the
    auth declares as the yielded request carries it, but for a declared query parameter that request's URL already
    holds, which keeps the server's value (a presigned URL's own). The POST is never sent again, and nothing the flow
    holds is edited. Whatever else the flow yields goes as it is, and no own request counts as an answer of the call's.
    """

    def __init__(
        self,
        auth: Auth,
        *,
        headers: frozenset[str],
        params: frozenset[str],
        trusts_origin: Callable[[httpx2.Origin], bool],
    ) -> None:
        """Run *auth*, marking which of *headers* (lower case) and *params* each request carries before it does.

        *trusts_origin* tells an origin the client trusts with the call's credentials, as the guard does.
        """
        self._auth = auth
        self._headers = headers
        self._params = params
        self._trusts_origin = trusts_origin

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        caller = request.extensions[CALLER_CREDENTIALS] = CallerCredentials(
            headers=frozenset(name for name in self._headers if name in request.headers),
            params=frozenset(name for name in self._params if name in request.url.params),
        )
        hook = flow_name(self._auth)
        # Each request the flow sent, by identity, as the flow last held it: the call's before the flow ran, and each
        # as it came back from its send. Each is kept alive here, so no other request takes its id.
        held = {id(request): (request, stamped_names(request))}
        # Every name the call's request carried, before a send changed it or after (a header the guard withheld).
        carried = (set(request.headers.keys()), set(request.url.params))
        run = _Flow(self._auth, request, hook)
        flow = self._auth.async_auth_flow(request)
        try:
            # A copy of the last request of the call's the server answered, as it was sent, once a redirect that changed
            # the call's method took it there: what the call goes on as.
            answered: httpx2.Request | None = None
            sent = await run.step(flow, None)
            while True:
                if (sender := run.own(sent)) is not None:
                    wire = run.prepared(sent, sender)
                    if sender is Sender.OWN:
                        self._refuse_copied(hook, wire, request)
                    with AUTH_SENDING.set(sender):
                        response = yield wire
                    response = await run.read(sender, response)
                else:
                    run.check_the_calls(sent)
                    self._refuse_undeclared(hook, sent, held, carried)
                    wire = sent
                    if answered is not None and self._is_the_calls_own(sent, request, caller):
                        wire = self._in_place_of(sent, answered)
                    run.sends_the_calls()
                    response = yield wire
                    if wire is not sent or self._is_the_calls_own(wire, request, caller):
                        answered = _redirected_from(wire, response, request) or answered
                held[id(sent)] = (sent, stamped_names(sent))
                if sent is request:
                    carried[0].update(request.headers.keys())
                    carried[1].update(request.url.params)
                sent = await run.step(flow, response)
        except StopAsyncIteration:
            run.ended()
            return
        finally:
            await flow.aclose()

    @staticmethod
    def _is_the_calls_own(sent: httpx2.Request, request: httpx2.Request, caller: CallerCredentials) -> bool:
        """Return whether *sent* is the call's own *request*: the object, or one built with its extensions as it was.

        One built with them has the call's method and URL, its query aside, which a flow may stamp; the GET a redirect
        made of it carries them too, and is not the call's own. *caller* is the mark the call's extensions carry.
        """
        if sent is request:
            return True
        same = sent.method == request.method and _resource(sent.url) == _resource(request.url)
        return same and sent.extensions.get(CALLER_CREDENTIALS) is caller

    def _in_place_of(self, sent: httpx2.Request, answered: httpx2.Request) -> httpx2.Request:
        """Return a new request as *answered* was sent, carrying the headers and parameters the auth declares as *sent*.

        A declared parameter *answered*'s URL holds keeps the server's value; one it lacks comes as *sent* has it.
        """
        headers = answered.headers.copy()
        for name in self._headers:
            if name in sent.headers:
                headers[name] = sent.headers[name]
            else:
                headers.pop(name, None)
        carries = self._params - set(answered.url.params)
        pairs = [(name, value) for name, value in sent.url.params.multi_items() if name in carries]
        url = with_query_pairs(answered.url, pairs)
        return httpx2.Request(answered.method, url, headers=headers, extensions=dict(answered.extensions))

    def _refuse_undeclared(
        self,
        hook: str,
        sent: httpx2.Request,
        held: dict[int, tuple[httpx2.Request, Stamped]],
        carried: tuple[set[str], set[str]],
    ) -> None:
        """Refuse a name *sent* carries that the auth does not declare and it did not when the flow last held it.

        A request the flow did not hold before (one it built) frames itself, and may carry any name the call's request
        *carried*: its header names and its query parameter names.
        """
        own = held.get(id(sent))
        declared = (self._headers, self._params)
        if own is not None:
            refuse_undeclared(self._auth, hook, sent, own[1], exempt=ALWAYS_SECRET_HEADERS, declared=declared)
            return
        headers = frozenset(sent.headers.keys()) - carried[0] - UNDECLARABLE - ALWAYS_SECRET_HEADERS - self._headers
        params = frozenset(sent.url.params) - carried[1] - self._params
        refuse_names(self._auth, hook, headers | params)

    def _refuse_copied(self, hook: str, sent: httpx2.Request, call: httpx2.Request) -> None:
        """Refuse *sent*, an own request, carrying a credential of *call*'s, as a copy of the call's headers carries it.

        The guard trusts an own request at the origin it is addressed to for what it carries, which may be a realm a
        server named: a name the auth declares, or ``Authorization``, ``Proxy-Authorization`` or ``Cookie``, with the
        call's value is the call's credential, and would go there with it. An origin the client trusts with the call's
        credentials (``base_url``'s, ``trusted_origins``) may have it: a refresh endpoint may want the call's token. The
        call's ``Cookie`` goes to the call's own origin alone, whatever else is trusted: the jar scopes a cookie to its
        domain, and would never send the API's session to a partner the client trusts.

        :raises TypeError: naming the flow, the credential and the origin, saying to build the request fresh, or to
            trust the origin if the credential is meant for it.
        """
        headers = [
            name
            for name in sorted(self._headers | ALWAYS_SECRET_HEADERS)
            if (values := sent.headers.get_list(name)) and values == call.headers.get_list(name)
        ]
        params = [
            f"?{name}="
            for name in sorted(self._params)
            if set(sent.url.params.get_list(name)) & set(call.url.params.get_list(name))
        ]
        where = f"{type(self._auth).__name__}.{hook}"
        if "cookie" in headers and sent.url.origin != call.url.origin:
            msg = (
                f"{where} yielded its own request carrying the call's cookie to {origin_text(sent.url.origin)}, "
                "another origin than the call's: the jar scopes a cookie to its domain, so build the request's headers "
                "fresh rather than copying the call's (headers=request.headers)"
            )
            raise TypeError(msg)
        if (headers or params) and not self._trusts_origin(sent.url.origin):
            msg = (
                f"{where} yielded its own request carrying the call's "
                f"{', '.join(headers + params)} to {origin_text(sent.url.origin)}, which the client does not trust "
                "with the call's credentials: an own request goes to the origin it is addressed to with what it "
                "carries, so build its headers and query fresh rather than copying the call's "
                "(headers=request.headers), or trust the origin (SecurityOptions(trusted_origins=)) if the credential "
                "is meant for it"
            )
            raise TypeError(msg)


#: What an auth flow's own code raises that would be taken for a send's failure: an ``OSError`` and an httpx2 error.
_SEND_FAILURES: Final = (httpx2.HTTPError, OSError)


class _Flow:
    """One run of an auth's flow, as :class:`_CallerMarking` drives it: what tells each request it yields apart.

    It holds the call's context and its body as the flow was handed them, the answer the flow was last sent, and the
    answer to the flow's last request while that was one of its own. A flow headgate does not ship has its own code
    marked as a mint's is (:data:`~headgate.security._credentials.AUTH_SENDING` and :data:`~headgate._auth.MINTING`),
    never a request of the call's; a ``CachedTokenAuth``'s mint marks itself, and prepares and reads its hops itself,
    whichever flow yields them.
    """

    __slots__ = (
        "_answer",
        "_body",
        "_context",
        "_own",
        "_own_answer",
        "_request",
        "_source",
        "_stream",
        "_where",
    )

    def __init__(self, auth: Auth, request: httpx2.Request, hook: str) -> None:
        """Run *auth*'s flow, named *hook*, for *request*, the call's."""
        self._request = request
        self._context = CallContext.find(request)
        self._source = type(auth).__name__
        self._where = f"{self._source}.{hook}"
        self._stream = request.stream
        self._body = _bytes_of(request.stream)
        self._own = not ships_its_flow(auth)
        self._answer: httpx2.Response | None = None
        self._own_answer: httpx2.Response | None = None

    async def step(
        self, flow: AsyncGenerator[httpx2.Request, httpx2.Response], response: httpx2.Response | None
    ) -> httpx2.Request:
        """Send *response* into *flow* (``None`` to start it), and return the next request it yields.

        What the own code of a flow headgate does not ship raises is its own (see :meth:`_raised`), but for an httpx2
        error on a request the flow sent, which is that request's failure; a shipped flow's errors pass as they are.

        :raises StopAsyncIteration: when the flow ends, or raised the status of the call's last answer, which it goes on
            with as if the flow had ended on it.
        """
        self._answer = response
        advance = anext(flow) if response is None else flow.asend(response)
        if not self._own:
            return await advance
        mark_minting(self._context, minting=True)
        try:
            with AUTH_SENDING.set(Sender.FLOW):
                return await advance
        except httpx2.HTTPStatusError as exc:
            self._raised(exc)
        except _SEND_FAILURES as exc:
            # A request the flow sent failed (the call's answer dropped as the flow read it): the client maps that.
            if not self._on_the_calls(exc):
                mark_raised_by_the_flow(exc)
            raise

    def _on_the_calls(self, exc: httpx2.HTTPError | OSError) -> bool:
        """Return whether *exc* is an httpx2 error on a request of the call's, which the flow's code was reading.

        It is the only request the flow sent whose failure its code can meet: httpx2 raises a send's failure outside
        the flow, and hands it an own request's answer already read.
        """
        if not isinstance(exc, httpx2.HTTPError):
            return False
        try:
            request = exc.request
        except RuntimeError:  # httpx2 raises when the error was built without a request
            return False
        return self._context is not None and CallContext.find(request) is self._context

    def _raised(self, exc: httpx2.HTTPStatusError) -> NoReturn:
        """Raise what an ``HTTPStatusError`` the flow's code raised means: the failure of the request it names.

        An own request's is raised as it is, for the client to map as that request's; the call's own last answer ends
        the flow, and an earlier answer of the call's is carried out to the client
        (:class:`~headgate._auth.CallAnswerError`), either way for the call to go on with as if the flow had ended on
        it. One that names any other request is the flow's own.

        :raises StopAsyncIteration: for the call's own last answer.
        """
        request = exc.request
        if request.extensions.get(AUTH_HOP):
            raise exc
        if self._context is not None and CallContext.find(request) is self._context:
            if exc.response is self._answer:
                raise StopAsyncIteration
            raise CallAnswerError(exc.response) from exc
        mark_raised_by_the_flow(exc)
        raise exc

    @staticmethod
    def own(sent: httpx2.Request) -> Sender | None:
        """Return what sent *sent* of the auth's own: ``OWN`` for one the flow marked, ``MINT`` for a mint's hop.

        A hop a ``CachedTokenAuth`` mint yielded is its mint's whichever flow yields it: one of the caller's that drives
        the auth's flow, as a wrapper adding a header does, included. One marked ``MINT`` by whoever set its extensions,
        or a mint's hop moved off the origin its mint addressed, is neither, and goes as nothing of the auth's own.
        """
        sender = sent.extensions.get(AUTH_HOP)
        if sender is Sender.OWN or (sender is Sender.MINT and _MINT_HOPS.get(sent) == sent.url.origin):
            return sender
        return None

    def prepared(self, sent: httpx2.Request, sender: Sender) -> httpx2.Request:
        """Return *sent*, the auth's own, prepared as a mint's hop is (a mint's hop its mint prepared itself).

        :raises TypeError: for the call's own request marked as the flow's own.
        """
        if sent is self._request:
            msg = (
                f"{self._where} marked the call's own request with own_request(): yield the call's request as it is, "
                "and mark only a request the flow sends of its own"
            )
            raise TypeError(msg)
        if sender is Sender.MINT:
            return sent
        return _prepare_hop(sent, self._request, self._source, Sender.OWN)

    async def read(self, sender: Sender, response: httpx2.Response) -> httpx2.Response:
        """Return the answer to the flow's own request read, up to 1 MiB; a mint's hop's its mint reads itself."""
        if sender is Sender.MINT:
            return response
        self._own_answer = await _read_hop(response, self._source, Sender.OWN)
        return self._own_answer

    def check_the_calls(self, sent: httpx2.Request) -> None:
        """Refuse *sent* unless it carries the call's context, and mark a body the flow wrote on it.

        A body is the flow's when it differs from the call's as the flow was handed it: in memory, or, once the flow
        read it, what the call's stream gave (:meth:`_original`). A stream the flow set of its own is the flow's.

        :raises TypeError: for a request that is neither the call's nor marked as the flow's own, naming both fixes,
            for the call's own request with its extensions replaced or cleared, and for one of the call's that carries
            an auth's own mark (:data:`~headgate.security._credentials.AUTH_HOP`) the flow set by hand.
        """
        if self._context is not None and CallContext.find(sent) is not self._context:
            if sent is self._request:
                msg = (
                    f"{self._where} yielded the call's request without the call's extensions: add to "
                    "request.extensions rather than replacing or clearing it"
                )
            else:
                msg = (
                    f"{self._where} yielded a request that is neither the call's nor marked as the flow's own: mark a "
                    "request of the flow's own with self.own_request(request); a rebuild of the call's own request is "
                    "built with extensions=request.extensions, or changes the call's request in place"
                )
            raise TypeError(msg)
        if AUTH_HOP in sent.extensions:
            # The guard would trust it at the origin its marks name, for what it carries: the flow's credential.
            msg = (
                f"{self._where} yielded a request of the call's marked by hand as an auth's own: mark a request of the "
                "flow's own with self.own_request(request), and yield the call's without the mark"
            )
            raise TypeError(msg)
        if sent.stream is self._stream or BODY_STAMPED in sent.extensions:
            return
        sending, original = _bytes_of(sent.stream), self._original()
        if sending is None or original is None or sending != original:
            sent.extensions[BODY_STAMPED] = self._where

    def _original(self) -> bytes | None:
        """Return the call's body as the flow was handed it, in memory, or once the flow read it, what its stream gave.

        ``None`` for a stream the flow has not read through the call's request (``aread()``): nothing tells its bytes.
        """
        if self._body is not None:
            return self._body
        try:
            return self._request.content
        except httpx2.RequestNotRead:
            return None

    def sends_the_calls(self) -> None:
        """Record that a request of the call's goes out next: no own request is the flow's last, nor is it minting."""
        self._own_answer = None
        if self._own:
            mark_minting(self._context, minting=False)

    def ended(self) -> None:
        """Settle the flow's end: it may not end on its own request, whose answer httpx2 would take for the call's.

        :raises httpx2.HTTPStatusError: for that request's error, as ``raise_for_status()`` raises it, for the client
            to map as that request's.
        :raises TypeError: for that request's success, naming the flow.
        """
        if self._own:
            mark_minting(self._context, minting=False)
        answer = self._own_answer
        if answer is None:
            return
        answer.raise_for_status()
        msg = (
            f"{self._where} ended on its own request, whose answer would be taken for the call's: yield the call's "
            "request after it, or raise its error (response.raise_for_status())"
        )
        raise TypeError(msg)


def _bytes_of(stream: httpx2.SyncByteStream | httpx2.AsyncByteStream) -> bytes | None:
    """Return the body *stream* sends when it is held in memory, or ``None`` for a stream."""
    return b"".join(stream) if isinstance(stream, httpx2.ByteStream) else None


def _resource(url: httpx2.URL) -> httpx2.URL:
    """Return *url* without its query and fragment: the resource a request names."""
    return url.copy_with(query=None, fragment=None)


def _redirected_from(wire: httpx2.Request, response: httpx2.Response, request: httpx2.Request) -> httpx2.Request | None:
    """Return a copy of the hop *response* answered, as it was sent, when a redirect made it of *wire*, a GET of a POST.

    *request* is the call's, whose method such a redirect changed; ``None`` when *wire* itself was answered, or the hop
    kept the call's method (a 307's, a 308's). A copy, since the flow may edit the hop it is handed.
    """
    hop = response.request
    if hop is wire or hop.method == request.method:
        return None
    return httpx2.Request(hop.method, hop.url, headers=hop.headers.copy(), extensions=dict(hop.extensions))


def mark_caller_credentials(auth: Auth | None, *, trusts_origin: Callable[[httpx2.Origin], bool]) -> httpx2.Auth | None:
    """Return *auth*, marking on each request which of its declared credentials the call set itself.

    Every auth headgate ships leaves a header or parameter the call set alone, so a call's own ``Authorization`` is
    sent under a name the cache represents by the auth's identity. The mark (:data:`CALLER_CREDENTIALS`) tells the
    view to label by the call's value instead. Its flow runs before the request hooks and the transport stack, so it
    is the only place that sees the request as the call built it. *trusts_origin* is the guard's: an own request may
    carry the call's credentials only to an origin it trusts.
    """
    if auth is None:
        return None
    headers = frozenset(name.lower() for name in auth.credential_headers)
    return _CallerMarking(auth, headers=headers, params=auth.credential_params, trusts_origin=trusts_origin)


class CredentialScope:
    """One client's rule for what the cache may store of a request and whose entry it is. See the module docstring."""

    __slots__ = (
        "_client_headers",
        "_dropped_headers",
        "_dropped_params",
        "_guarded",
        "_identities",
        "_partitioned",
        "_represented_headers",
        "_represented_params",
    )

    def __init__(
        self,
        stamper: CredentialStamper | None = None,
        *,
        partition: Partition = Partition.CREDENTIAL,
        carriers: Iterable[CredentialCarrier] = (),
        client_headers: Iterable[str] = (),
        guard: Guard | None = None,
    ) -> None:
        """Strip what *stamper* and *carriers* declare, and partition by their credentials under the default partition.

        *stamper* is the client's auth, represented by its identity. Each of *carriers* (the client's middleware) has
        what it declares dropped too, represented by its identity when it is a
        :class:`~headgate.security.CredentialStamper` and by the values otherwise. *client_headers* names the headers
        the client sets on every request, which label the partition by their values. The names are read once, here.

        A client with a *guard* (it refuses private hosts) gets entries of its own under either partition, labeled by
        the guard's check and resolver and whether its transport pins, so it is never served a body that an unguarded
        client, or one whose guard admits more, fetched from a host it would refuse: a cache hit is not vetted.

        :raises TypeError: for a credential identity, the auth's or a middleware's, that is no buffer (the key as text,
            or ``None``), or no method (a property), naming the class whose it is.
        """
        sources = list(carriers)
        if stamper is not None:
            sources.insert(0, stamper)
        identities: list[bytes] = []
        dropped_headers, dropped_params = set(ALWAYS_SECRET_HEADERS), set[str]()
        represented_headers, represented_params = set[str](), set[str]()
        for source in sources:
            headers = {name.lower() for name in source.credential_headers}
            params = set(source.credential_params)
            dropped_headers |= headers
            dropped_params |= params
            if isinstance(source, CredentialStamper):
                kind = type(source)
                read: object = source.credential_identity
                if not callable(read):
                    # Its type alone, as below.
                    msg = (
                        f"{kind.__name__}.credential_identity is a method returning bytes, the credential's secret "
                        f"material, such as key.encode(), not a property or an attribute (got {named(read)})"
                    )
                    raise TypeError(msg)
                identity = read()
                if not isinstance(identity, Buffer):
                    # Its type alone: the identity is the credential's secret material.
                    msg = (
                        f"{kind.__name__}.credential_identity returns bytes, the credential's secret material, such as "
                        f"key.encode() (got {named(identity)})"
                    )
                    raise TypeError(msg)
                # Copied, so a buffer the stamper changes later (a bytearray) labels as the bytes it held here.
                identities += (b"auth", f"{kind.__module__}.{kind.__qualname__}".encode(), bytes(identity))
                represented_headers |= headers
                represented_params |= params
        self._identities = tuple(identities)
        self._dropped_headers = frozenset(dropped_headers)
        self._dropped_params = frozenset(dropped_params)
        self._represented_headers = frozenset(represented_headers)
        self._represented_params = frozenset(represented_params)
        self._client_headers = frozenset(name.lower() for name in client_headers) - self._dropped_headers
        self._partitioned = partition is Partition.CREDENTIAL
        self._guarded = () if guard is None else (b"guarded", _guard_label(guard))

    def view(self, request: httpx2.Request) -> tuple[httpx2.URL, httpx2.Headers]:
        """Return the URL and headers hishel gets for *request*: no credential, and its partition label if any."""
        caller = request.extensions.get(CALLER_CREDENTIALS, _NOTHING_SET)
        kept_headers, credentials = self._view_headers(request, caller)
        url = request.url
        secret: set[str] = set()
        secret_params: list[bytes] = []
        # The query is kept, and a secret labels, as sent: decoded, two that differ in a byte would be one entry.
        for name, pair in query_pairs(url):
            if name in self._dropped_params or is_secret_param(name):
                secret.add(name)
                if name not in self._represented_params or name in caller.params:
                    secret_params.extend((b"param", name.encode(), pair.partition("=")[2].encode()))
        if url.userinfo:
            credentials.extend((b"userinfo", url.userinfo))
        stored = url.copy_with(userinfo=b"", fragment=self._label(credentials, secret_params))
        return without_query_names(stored, secret), httpx2.Headers(kept_headers)

    def _view_headers(
        self, request: httpx2.Request, caller: CallerCredentials
    ) -> tuple[list[tuple[bytes, bytes]], list[bytes]]:
        """Return *request*'s headers as hishel stores them, each a digest, and the credentials its label is made of."""
        credentials: list[bytes] = []
        kept_headers: list[tuple[bytes, bytes]] = []
        explicit = request.extensions.get(EXPLICIT_HEADERS)
        view_headers = explicit.view if isinstance(explicit, ExplicitHeaders) else frozenset[str]()
        for raw_name, raw_value in request.headers.raw:
            name = raw_name.decode("latin-1").lower()
            if name not in self._dropped_headers:
                kept_headers.append((raw_name, _digest(b"value", name.encode("latin-1"), raw_value).encode()))
                if name in self._client_headers or name in view_headers:
                    credentials.extend((b"client", name.encode("latin-1"), raw_value))
            elif name not in self._represented_headers or name in caller.headers:
                credentials.extend((b"header", name.encode("latin-1"), raw_value))
        if "accept" not in request.headers:
            # Every lookup compares Accept: none sent is a digest too, so it matches no entry a process started apart
            # stored. A sent one is always kept, since no auth or middleware may declare it a credential.
            kept_headers.append((b"accept", _digest(b"absent", b"accept").encode()))
        return kept_headers, credentials

    def _label(self, credentials: list[bytes], secret_params: list[bytes]) -> str | None:
        """Return the fragment naming the request's partition, or ``None`` for a request with nothing to keep apart.

        Under :attr:`Partition.SHARED <headgate.cache.Partition.SHARED>` only *secret_params* count, since they may be
        ordinary parameters that happen to have a secret name. A guarded client's label says so under either.
        """
        kept = [*self._identities, *credentials, *secret_params] if self._partitioned else secret_params
        parts = [*self._guarded, *kept]
        if not parts:
            return None
        return _LABEL_PREFIX + _digest(*parts)


def _digest(*parts: bytes) -> str:
    """Return the HMAC-SHA256 of *parts* under the per-process key, as hex."""
    mac = hmac.new(_PARTITION_KEY, digestmod=hashlib.sha256)
    for part in parts:
        # Length-prefixed, so no two different sequences of parts feed the MAC the same bytes.
        mac.update(len(part).to_bytes(8, "big"))
        mac.update(part)
    return mac.hexdigest()


def credential_scope(
    cache: HttpCache,
    auth: Auth | None,
    *,
    middleware: Iterable[CredentialCarrier] = (),
    headers: Iterable[str] = (),
    guard: Guard | None = None,
) -> CredentialScope:
    """Return the :class:`CredentialScope` for a client with *cache*, *auth*, *middleware* and client-wide *headers*.

    A client with a *guard*, one that refuses private hosts, gets entries of its own, apart from every other guard's.
    """
    return CredentialScope(auth, partition=cache.partition, carriers=middleware, client_headers=headers, guard=guard)


#: What decides which hosts a guarded client reaches: its SSRF guard's address check and resolver, and whether its
#: transport pins each connection to the addresses the guard vetted (one that does not looks the name up again).
type Guard = tuple[object, object, bool]

#: A guard's key: for each of its parts, the identities of the objects that decide it.
type _GuardKey = tuple[tuple[int, ...], ...]


@dataclass(frozen=True, slots=True)
class _GuardEntry:
    """A guard in use: its label, and a weak reference to each object its key names (``None`` for an immortal one)."""

    #: The label its entries carry, drawn at random, once.
    label: bytes
    #: What reaches the key's objects, in its order, without keeping them alive.
    refs: tuple[weakref.ref[object] | None, ...]


#: Each guard in use, by its key. An entry holds no object of its guard, so a guard that reaches its own client (an
#: SDK's method as the check) never keeps it alive; it goes when one of them is collected.
_GUARD_LABELS: Final[dict[_GuardKey, _GuardEntry]] = {}
#: Reentrant: a collection run while the table is locked may collect a guard's object, whose entry then goes.
_GUARD_LABELS_LOCK: Final = threading.RLock()


def _is_immortal(value: object) -> bool:
    """Return whether *value* lives as long as the process, so its identity is never another object's."""
    return value is None or value is True or value is False


#: The label of the default guard's entries (the default check and resolver), one in every process: those forked from
#: one that imported headgate share the partition key, and so its entries, whenever their clients were built.
_DEFAULT_GUARD: Final = b"default"


def _guard_label(guard: Guard) -> bytes:
    """Return the label of *guard*'s entries: one per guard, so two guards that differ never share one.

    The default guard's label is fixed (one for each pinning), so processes forked from one that imported headgate,
    which share its partition key, share its entries whenever their clients were built; processes started apart share
    no entry at all. Any other guard's is drawn at random, when its first client is built, so no two guards ever share
    one, in one process or across forked ones (which share only the labels drawn before the fork). A guard is told by
    the identities of the objects that decide it,
    not by equality: a check or a resolver need not be hashable, and two that compare equal may still decide
    differently. A Python method counts as its object and its function, so ``tenant.resolve`` read for each client is
    one resolver; separate objects, however equal, are separate guards. An entry is taken only while each of its weak
    references still reaches the object it was made for, so an object built later where one was collected never
    inherits its label, whether or not the entry went: a weak reference's callback may never run, at the
    interpreter's exit, say. A guard with an object that takes no weak reference (a slotted one, or a method of one)
    draws a label of its own, shared with no client.
    """
    check, resolver, pinned = guard
    if check is forbidden_reason and resolver is None:
        return _DEFAULT_GUARD + (b":pinned" if pinned else b":unpinned")
    objects = [deciders(part) for part in guard]
    key = tuple(tuple(map(id, group)) for group in objects)
    flat = [value for group in objects for value in group]
    with _GUARD_LABELS_LOCK:
        entry = _GUARD_LABELS.get(key)
        if entry is not None and _still_reaches(entry, flat):
            return entry.label
        label = secrets.token_bytes(16)
        forget = functools.partial(_forget_guard, key)
        try:
            refs = tuple(None if _is_immortal(value) else weakref.ref(value, forget) for value in flat)
        except TypeError:
            return label
        _GUARD_LABELS[key] = _GuardEntry(label, refs)
    return label


def _still_reaches(entry: _GuardEntry, objects: list[object]) -> bool:
    """Return whether each of *entry*'s references still reaches the one of *objects* in its place."""
    return all(ref is None or ref() is obj for ref, obj in zip(entry.refs, objects, strict=True))


def _forget_guard(key: _GuardKey, gone: weakref.ref[object]) -> None:
    """Drop *key*'s entry, whose object *gone* reached was collected, unless a newer entry has taken its place.

    Not while the interpreter exits: a daemon thread it froze may hold the lock, which would never be let go, and an
    entry left behind is never taken, since its reference reaches nothing.
    """
    if sys.is_finalizing():
        return
    with _GUARD_LABELS_LOCK:
        entry = _GUARD_LABELS.get(key)
        if entry is not None and any(ref is gone for ref in entry.refs):
            del _GUARD_LABELS[key]
