# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Every error class and the values they carry, defined once and exported from their public homes.

``headgate`` exports the six a caller catches most and :mod:`headgate.errors` every other one, ``ErrorDetails`` and
``Problem``; neither binds the other's, so each name has one import. See :mod:`headgate.errors` for the taxonomy.

It imports nothing at runtime beyond the standard library and :mod:`headgate._core`, since every layer above a client
imports it. The mark on a ``TypeError`` that is a reader's own mistake (:func:`reader_misuse`) is here too, since
``RefusedError`` raises one.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, TypedDict, Unpack, final, override

from headgate._core import named, sealed

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = [
    "SNIPPET_LIMIT",
    "AuthError",
    "CircuitOpenError",
    "ClientConfigurationError",
    "ClientError",
    "ClientTimeoutError",
    "DecodeError",
    "ErrorDetails",
    "ForbiddenDestinationError",
    "PageLimitError",
    "Problem",
    "RateLimitError",
    "RefusedError",
    "ResponseParseError",
    "ResponseTooLargeError",
    "TransportError",
    "UpstreamStatusError",
    "is_reader_misuse",
    "reader_misuse",
]

#: Cap on what a status error's message says of the response body, a snippet of it or a problem's title and detail:
#: enough for a provider's structured reason, not enough to turn an HTML error page into a payload.
SNIPPET_LIMIT: Final = 300

#: The mark on a ``TypeError`` a reader raised for its own hook's broken contract (see :func:`reader_misuse`).
_READER_MISUSE: Final = "headgate.reader_misuse"


def reader_misuse(message: str) -> TypeError:
    """Return a ``TypeError`` for a reader's own hook that broke its contract: the caller's bug, never the body's.

    A ``TypeError`` is otherwise a shape error (a decode function's ``Model(**data)`` raises one for a body of another
    shape), so it is marked, and the client and the token mint raise a marked one as it is (:func:`is_reader_misuse`).
    The class is ``TypeError`` itself, so no private name reaches a traceback.
    """
    error = TypeError(message)
    vars(error)[_READER_MISUSE] = True
    return error


def is_reader_misuse(error: BaseException) -> bool:
    """Return whether *error* is a reader's misuse, from :func:`reader_misuse`."""
    return vars(error).get(_READER_MISUSE) is True


@final
@sealed("raise DecodeError itself, which the client turns into ResponseParseError")
class DecodeError(Exception):
    """A response body could not be decoded into the declared type; raised for every :class:`~headgate.Codec`."""


def _is_absent(text: str | None) -> bool:
    """Whether an optional message part is missing: ``None``, or empty, which would render as a bare delimiter."""
    return text is None or text == ""


type _ClientErrorState = tuple[type[ClientError], tuple[object, ...], dict[str, object]]
type _ClientErrorRebuild = Callable[[type[ClientError], tuple[object, ...], dict[str, object]], ClientError]


def _rebuild_client_error(cls: type[ClientError], args: tuple[object, ...], state: dict[str, object]) -> ClientError:
    """Reconstruct a pickled ``ClientError`` without re-running ``__init__``, restoring its ``args`` and attributes."""
    obj = cls.__new__(cls)
    obj.args = args
    obj.__dict__.update(state)
    return obj


class ErrorDetails(TypedDict, total=False):
    """What a ``ClientError`` records about the call that raised it, beyond its message; every key is optional.

    ``source`` names who failed: for a failure of the call, the client, by its ``base_url``'s host and a port that is
    not the scheme's default (``api.github.com``, ``api.example:8443``); for a failure of the auth's own work, the auth,
    by its class name (``ShopTokenAuth``): a request it sends of its own (a ``CachedTokenAuth`` mint's hop, an
    ``Auth.own_request``), the token response it reads, or a token or a rotated credential it refuses. ``url`` is
    sanitized and bounded. ``attempts`` counts the call's sends; ``retry_after`` is the delay the upstream asked for, in
    seconds; ``sent`` says whether any byte of the call can have reached the network.

    ``retryable`` says whether sending the call again later could succeed and is safe as it stands. For a status or a
    network failure it is the call's retry policy's verdict: a status in its ``statuses`` or a network failure, and only
    when sending again is safe for the method, unless the server's ``x-should-retry: true`` or ``false`` on an error
    status, which a policy follows by default, says otherwise. It is ``True`` for the refusals headgate makes before
    the call is sent that a later send may pass: an open breaker, a rate budget paused past the deadline or whose turn
    came after it, and a deadline that passed before any send of the call went to the network. It is ``True`` too for
    a token mint's failure, nothing of the call having been sent, when sending again could cure it: a status the
    default retry policy would re-send, whatever the client's own policy, as the token endpoint's ``x-should-retry:
    true`` or ``false`` on an error status says, else one in its ``statuses`` (408, 425, 429, 500, 502, 503, 504), or a
    network failure.
    """

    source: str | None
    method: str | None
    url: str | None
    request_id: str | None
    attempts: int | None
    retryable: bool
    retry_after: float | None
    sent: bool | None


class ClientError(Exception):
    """Base for every failure a client raises: the network's, the upstream's answer, the call's own configuration.

    ``source`` names who failed, the client by its ``base_url``'s host (``api.github.com``) or an auth by its class name
    for a failure of its own work (``ShopTokenAuth``), and prefixes the message as ``[source]``. Subclasses distinguish
    failure modes so callers can branch on them. The read-only attributes :attr:`source`, :attr:`method`, :attr:`url`,
    :attr:`request_id`, :attr:`attempts`, :attr:`retryable`, :attr:`retry_after` and :attr:`sent` describe the call (see
    :class:`ErrorDetails`); each is ``None`` (``retryable``: ``False``) when the raiser did not know it. Every attribute
    of every error is read-only, so what an error says about a call cannot be rewritten after it is raised.
    """

    def __init__(self, message: str, **details: Unpack[ErrorDetails]) -> None:
        """Record *details*, and build the message, prefixed with ``[source]`` when a source is named."""
        self._source = source = details.get("source")
        self._method = details.get("method")
        self._url = details.get("url")
        self._request_id = details.get("request_id")
        self._attempts = details.get("attempts")
        self._retryable = details.get("retryable", False)
        self._retry_after = details.get("retry_after")
        self._sent = details.get("sent")
        super().__init__(message if _is_absent(source) else f"[{source}] {message}")

    @property
    def source(self) -> str | None:
        """Who failed, which also prefixes the message: the client's ``base_url`` host, or the auth's class name.

        A failure of the call names the client by its ``base_url``'s host, with a port that is not the scheme's
        default (``api.example:8443``). A failure of the auth's own work names the auth's class instead
        (``ShopTokenAuth``): a request it sends of its own (a ``CachedTokenAuth`` mint's hop, an ``Auth.own_request``),
        the token response it reads, or a token or a rotated credential it refuses. ``None`` when the raiser named no
        one.
        """
        return self._source

    @property
    def method(self) -> str | None:
        """The request method of the call that failed."""
        return self._method

    @property
    def url(self) -> str | None:
        """The URL of the call that failed, credentials redacted and bounded."""
        return self._url

    @property
    def request_id(self) -> str | None:
        """The upstream's request id for the final response, from the first ``request_id_headers`` header it sent."""
        return self._request_id

    @property
    def attempts(self) -> int | None:
        """How many sends the call made, retries and followed redirects included."""
        return self._attempts

    @property
    def retryable(self) -> bool:
        """Whether sending the call again could succeed."""
        return self._retryable

    @property
    def retry_after(self) -> float | None:
        """The seconds the upstream (or an open breaker) asked the caller to wait before sending again."""
        return self._retry_after

    @property
    def sent(self) -> bool | None:
        """Whether any byte of the call can have reached the network, by any send of it, its redirects included.

        ``False`` only when no byte left: every send was refused or failed before it wrote anything. ``True`` when some
        may have, so a write may have been processed. ``None`` on an error no client call raised.
        """
        return self._sent

    @override
    def __reduce__(self) -> tuple[_ClientErrorRebuild, _ClientErrorState]:
        """Reduce to a rebuild of ``type(self)`` from its arguments and attributes, which every subclass shares."""
        return (_rebuild_client_error, (type(self), self.args, dict[str, object](self.__dict__)))


class TransportError(ClientError):
    """Network or connection failure that survived retries, or a refusal by an open circuit breaker."""


class ClientTimeoutError(TransportError):
    """Connect or read timeout that survived retries, or the call's deadline passing; a boundary would map it to 504."""


class CircuitOpenError(TransportError):
    """The host's circuit breaker refused the call without sending it; ``retry_after`` is the cooldown left."""


def _freeze(value: object) -> object:
    """Return a JSON value with every object made a read-only mapping and every array a tuple, at any depth."""
    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _freeze(item) for key, item in value.items()})
    if isinstance(value, list | tuple):
        return tuple(_freeze(item) for item in value)
    return value


def _thaw(value: object) -> object:
    """Return a frozen JSON value (see :func:`_freeze`) as plain dicts and lists, which pickle."""
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


#: What a :class:`Problem` pickles as: its fields in order, ``extensions`` thawed.
type _ProblemState = tuple[str, str | None, int | None, str | None, str | None, object]


@final
@sealed("read the Problem an UpstreamStatusError carries")
@dataclass(frozen=True, slots=True, kw_only=True)
class Problem:
    """An RFC 9457 problem detail an upstream sent as ``application/problem+json``.

    The standard members are typed; a member of the wrong JSON type is ignored, as the RFC requires. Every other member
    is in ``extensions``, read-only at any depth. ``type`` defaults to ``"about:blank"``.
    """

    type: str = "about:blank"
    title: str | None = None
    status: int | None = None
    detail: str | None = None
    instance: str | None = None
    extensions: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Freeze ``extensions``, at every depth, into read-only mappings and tuples."""
        object.__setattr__(self, "extensions", _freeze(self.extensions))

    @override
    def __getstate__(self) -> _ProblemState:
        """Return the fields with ``extensions`` thawed, since a read-only mapping does not pickle."""
        return (self.type, self.title, self.status, self.detail, self.instance, _thaw(self.extensions))

    def __setstate__(self, state: _ProblemState) -> None:
        """Restore the fields from :meth:`__getstate__`, freezing ``extensions`` again."""
        for name, value in zip(("type", "title", "status", "detail", "instance"), state, strict=False):
            object.__setattr__(self, name, value)
        object.__setattr__(self, "extensions", _freeze(state[-1]))


def _problem_summary(problem: Problem | None) -> str | None:
    """Return *problem*'s title and detail on one line, cut to :data:`SNIPPET_LIMIT`; ``None`` when it names neither."""
    members = () if problem is None else (problem.title, problem.detail)
    named_members = [text for text in members if text is not None and text.strip()]
    if not named_members:
        return None
    text = " ".join(": ".join(named_members).split())
    return text if len(text) <= SNIPPET_LIMIT else text[:SNIPPET_LIMIT] + "…"


class UpstreamStatusError(ClientError):
    """The upstream answered with a failure: a non-2xx that survived retries, or a refusal written in a 2xx body.

    ``status_code`` is the status the wire sent, or the endpoint's documented success status for a refusal written
    inside a success body. It is never invented, so it is ``None`` for the one refusal no response answered: a
    :class:`RateLimitError` from the client's own rate budget, paused at the server's request past the call's deadline.

    ``code`` is the provider's own code where something named one (a reader's ``RefusedError``). The status ladder sets
    none, so an undeclared 4xx or 5xx carries ``code=None``. An empty code is still a code, and the message names it.

    ``body`` is a bounded, single-line snippet of the response body (``None`` for a blank one), folded into the
    message: the upstream's own reason for a 4xx is the diagnosis, and dropping it forces a manual reproduction just
    to read it.

    ``problem`` is the RFC 9457 problem detail the body carried, if it was one; when it names a title or a detail, the
    message ends with them, cut to 300 characters, instead of the body, which ``body`` still holds.

    Every subclass shares this constructor. A subclass names what kind of refusal it was (a credential, a rate limit or
    quota), never what status it arrived with.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None,
        code: str | None = None,
        body: str | None = None,
        problem: Problem | None = None,
        **details: Unpack[ErrorDetails],
    ) -> None:
        """Record the status, code, body and problem, and fold the status, code and the body's reason into the message.

        The body's reason is *problem*'s title and detail when it names either, else the *body* snippet; a blank
        *body* is none, kept as ``None``.
        """
        body = body if body is not None and body.strip() else None
        self._status_code = status_code
        self._code = code
        self._body = body
        self._problem = problem
        tags = [f"status={status_code}"] if status_code is not None else []
        if code is not None:
            tags.append(f"code={code}")
        tag = f" ({', '.join(tags)})" if tags else ""
        reason = _problem_summary(problem) or body
        detail = "" if _is_absent(reason) else f" — {reason}"
        super().__init__(f"{message}{tag}{detail}", **details)

    @property
    def status_code(self) -> int | None:
        """The status the wire sent, the success status of a refusal in a success body, or ``None`` with no response."""
        return self._status_code

    @property
    def code(self) -> str | None:
        """The provider's own code for the refusal, where something named one."""
        return self._code

    @property
    def body(self) -> str | None:
        """A bounded, single-line snippet of the response body, or ``None`` for a blank body or none."""
        return self._body

    @property
    def problem(self) -> Problem | None:
        """The RFC 9457 problem detail the response body carried, or ``None``."""
        return self._problem


class RateLimitError(UpstreamStatusError):
    """The provider's rate limit or quota refused us.

    A 429 that survived retries, or a quota refusal the provider wrote inside a 200 body. The status is whichever the
    wire sent. An in-band one bypasses the retry backoff and the breaker, because a 200 looks healthy to both, so
    retrying it is the caller's call.
    """


class AuthError(UpstreamStatusError):
    """Our own credential was refused.

    A 401 or 403 from the status ladder, or a host's refusal naming the credential in another shape (a redirect to a
    sign-in page, which a client's ``response_check=`` check names). The status is never invented.
    """


@final
@sealed("name the error it becomes with kind=, an UpstreamStatusError subclass of your own if need be")
class RefusedError(Exception):
    """A provider's refusal, as a reader or a response check saw it.

    A reader raises it for a refusal written inside a body (an error envelope, a ``REQUEST_NOT_PROCESSED`` status, a
    vendor error code); a reader's ``refuse`` and a client's ``response_check`` each return one instead. The base
    client is its only catcher, and turns it into ``kind(str(refused), status_code=<the status the wire sent>,
    code=code, ...)``, so a refusal in a 200 body carries 200.

    Its message is its ``str``, as any exception's. ``code`` is the provider's own code. ``kind`` is the
    ``ClientError`` class that code means: ``AuthError`` for a credential, ``RateLimitError`` for a quota or rate
    limit, and ``UpstreamStatusError`` otherwise.

    It is an exception rather than a return value because ``T | RefusedError`` would widen every reader's type and
    blur a refusal with the values a reader legitimately returns. It is not a ``ClientError``: the base client
    converts it before a caller of the client sees it.
    """

    def __init__(
        self, message: str, *, code: str | int | None = None, kind: type[UpstreamStatusError] = UpstreamStatusError
    ) -> None:
        """Record the refusal's *message*, the provider's *code*, and the ``ClientError`` *kind* it becomes.

        An ``int`` *code*, as a JSON body carries one, is kept as its text, ``"42"``, the ``str`` the error carries.

        :raises TypeError: for a *code* that is neither a ``str``, an ``int`` (a ``bool`` is none) nor ``None``, and
            a *kind* that is not an :class:`UpstreamStatusError` subclass, which the client could not raise the
            refusal as: checked here, not when the refusal is raised, and marked as the caller's own mistake, so a
            client raises it as it is from a reader's hook, never as the body's fault.
        """
        if not (code is None or isinstance(code, str) or (isinstance(code, int) and not isinstance(code, bool))):
            msg = (
                f"code= takes the provider's own code, a str or an int, or None for none (got {named(code)}): pass "
                "it as text, code=str(...)"
            )
            raise reader_misuse(msg)
        if not (isinstance(kind, type) and issubclass(kind, UpstreamStatusError)):
            msg = (
                f"kind= takes the UpstreamStatusError subclass the client raises the refusal as (got {named(kind)}): "
                "write kind=AuthError for a credential, kind=RateLimitError for a quota or a rate limit, or leave it "
                "out for UpstreamStatusError"
            )
            raise reader_misuse(msg)
        super().__init__(message)
        # int() first, so an IntEnum member, or any int subclass, is kept as its digits.
        self._code = code if code is None or isinstance(code, str) else str(int(code))
        self._kind = kind

    @override
    def __repr__(self) -> str:
        """Return the refusal as it is built: ``RefusedError('quota spent', code='Q', kind=RateLimitError)``."""
        message = str(self)
        return f"RefusedError({message!r}, code={self._code!r}, kind={self._kind.__qualname__})"

    @property
    def code(self) -> str | None:
        """The provider's own code for the refusal."""
        return self._code

    @property
    def kind(self) -> type[UpstreamStatusError]:
        """The ``ClientError`` class the client raises the refusal as."""
        return self._kind


class ClientConfigurationError(ClientError):
    """Our own configuration is wrong; no retry can fix it.

    Distinct from :class:`AuthError`, which is a 401/403 the upstream returned. This is raised without any bad status at
    all: the mint succeeded and told us something about our own setup that the client cannot work with (a rotating
    credential where a static one is required, say). An operator has to change something.
    """


class ResponseParseError(ClientError):
    """The body could not be decoded or validated into the expected type.

    Raised for a 2xx body its reader could not read, naming the status, the request line and the reader's diagnosis
    (bounded); and for a token response a ``CachedTokenAuth`` could not read. ``status_code`` and ``content_type`` are
    the response's, when there was one.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        content_type: str | None = None,
        **details: Unpack[ErrorDetails],
    ) -> None:
        """Record the response's status and content type beside the message."""
        self._status_code = status_code
        self._content_type = content_type
        super().__init__(message, **details)

    @property
    def status_code(self) -> int | None:
        """The status of the response whose body could not be read."""
        return self._status_code

    @property
    def content_type(self) -> str | None:
        """The ``Content-Type`` the response declared."""
        return self._content_type


class ResponseTooLargeError(ClientError):
    """The response body exceeded the client's size ceiling and the transfer was aborted.

    Raised before the body is fully buffered, so an upstream cannot exhaust memory. The decompressed byte count is what
    is measured, since ``Content-Length`` reports the compressed size and a gzip bomb clears any header check. A plain
    ``ClientError``, so a boundary treats it as the upstream misbehaving.
    """


class ForbiddenDestinationError(ClientError):
    """A request was refused before it was sent, because of where it was going.

    Raised by the SSRF guard (``SecurityOptions(block_private_hosts=True)``) for a host that is, or resolves to, an
    address that is not globally routable: loopback, private, link-local, multicast, reserved or unspecified,
    IPv4-mapped and NAT64 forms included. The destination usually comes from data (a redirect, a cursor URL, a URL a
    user supplied) rather than from configuration, so it is its own subtype rather than a
    :class:`ClientConfigurationError`: a boundary can answer it as the caller's bad input. Also raised for a request
    an auth flow sends of its own (:meth:`~headgate.Auth.own_request`) addressed to an origin neither trusted nor in
    its auth's :attr:`~headgate.Auth.own_request_origins`, which a server may have named; for one, or a
    :class:`~headgate.CachedTokenAuth` mint's hop, redirected off the origin it was addressed to, a trusted one's
    included, each named for the auth and that request; and for a body a hook or an auth flow wrote, about to go to an
    origin the client does not trust. Nothing was sent, so it is never retried and never charged to a circuit breaker.
    """


class PageLimitError(ClientError):
    """A paginated walk reached its page budget (``paginate(max_pages=...)``) with more pages still to come.

    The pages fetched so far were yielded; what follows was not fetched, so the result is incomplete. ``pages`` is the
    number of pages fetched. A walk whose last page falls exactly on the budget ends normally, and
    ``on_limit="stop"`` ends a walk at the budget without raising.
    """

    def __init__(self, message: str, *, pages: int, **details: Unpack[ErrorDetails]) -> None:
        """Record *pages*, the pages fetched, with the *details* of the page that would have come next."""
        super().__init__(message, **details)
        self._pages = pages

    @property
    def pages(self) -> int:
        """The number of pages the walk fetched."""
        return self._pages
