# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""headgate: an async HTTP client with retry, rate limiting, circuit breaking and declared responses.

Built on ``httpx2``; Python 3.14 or newer. An SDK holds a :class:`Client`, configures it with a :class:`CallPolicy`
(its :class:`Rate`, or a shared :class:`RateBudget`, among the rest) and :class:`HttpOptions`, and picks a codec:
``headgate.msgspec``, ``headgate.pydantic``, or any library as a :class:`Codec` of its own. Exported here is what a
client is written with, and each name only here:

* the client: :class:`Client`, :data:`Method`, :data:`CallUrl` (what a verb takes as its URL),
  :class:`RequestOptions`, :class:`CallOptions`, :class:`ViewOptions`;
* configuration: :class:`CallPolicy`, :class:`HttpOptions`, :class:`SecurityOptions`, :class:`Timeouts` (with
  :attr:`Timeouts.DEFAULT`), :class:`Route`, :class:`RouteOptions`, :class:`IdempotencyKeys`, :data:`ResponseCheck`;
* middleware: :class:`Middleware`, :data:`Next` (what a middleware calls to continue) and :func:`call_view` (what it
  reads of its call);
* the policy values a client usually sets: :class:`RetryPolicy`, :class:`BreakerPolicy`, :class:`Rate`,
  :class:`RateBudget` and :class:`HttpCache`;
* declared responses: :class:`Expect`, :class:`Reader` and the readers :data:`as_json`, :data:`as_bytes`,
  :data:`as_text`, :func:`body_reader`, :data:`nothing` and :data:`as_events`;
* codecs: :class:`Codec`, and :func:`reader_for`, :func:`writer_for` and :func:`decode_with`, which build a reader, a
  writer and a decode on any codec;
* request bodies: :data:`Body`, one of :class:`Json`, :class:`Form`, :class:`Multipart` (its files an
  :data:`UploadFiles` of :data:`UploadFile` entries, each sending an :data:`UploadContent`), :class:`Raw` (its content a
  :data:`RawContent`) and a :data:`Writer`'s :class:`EncodedBody`;
* auth: :class:`Auth`, the one type ``auth=`` takes, and :class:`BearerAuth`, :class:`StaticHeaderAuth`,
  :class:`QueryParamAuth`, :class:`SigningAuth`, :class:`CachedTokenAuth` and :class:`Minted`;
* pages: :meth:`Client.paginate`'s :class:`Paginated`;
* the errors a caller catches most: :class:`ClientError`, :class:`TransportError`, :class:`ClientTimeoutError`,
  :class:`UpstreamStatusError`, :class:`AuthError` and :class:`RateLimitError`.

Everything else lives once, in its subpackage: the pagers (:mod:`headgate.pagination`), the other errors and
``Problem`` (:mod:`headgate.errors`), the finer policy values (:mod:`headgate.retry`'s ``Backoff``, ``Hedge`` and
``RetryBudget``; :mod:`headgate.ratelimit`'s ``Adaptive``; :mod:`headgate.breaker`'s ``BreakerRegistry``), the cache's
partitions and conditional reads (:mod:`headgate.cache`), ``Stream`` (:mod:`headgate.streaming`), the seams
(:mod:`headgate.security`, :mod:`headgate.timing`), events and their ``Observer`` (:mod:`headgate.events`) and the
testing kit (:mod:`headgate.testing`).
"""

from headgate._auth import (
    Auth,
    BearerAuth,
    CachedTokenAuth,
    Minted,
    QueryParamAuth,
    SigningAuth,
    StaticHeaderAuth,
)
from headgate._call_options import CallOptions, RequestOptions
from headgate._client import Client, Method
from headgate._codec import Codec, decode_with, reader_for, writer_for
from headgate._core import call_view
from headgate._core import rehome as _rehome
from headgate._errors import (
    AuthError,
    ClientError,
    ClientTimeoutError,
    RateLimitError,
    TransportError,
    UpstreamStatusError,
)
from headgate._middleware import Middleware, Next
from headgate._options import (
    CallPolicy,
    HttpOptions,
    IdempotencyKeys,
    Route,
    RouteOptions,
    SecurityOptions,
    Timeouts,
)
from headgate._request_body import (
    Body,
    EncodedBody,
    Form,
    Json,
    Multipart,
    Raw,
    RawContent,
    UploadContent,
    UploadFile,
    UploadFiles,
    Writer,
)
from headgate._responses import (
    Expect,
    Reader,
    ResponseCheck,
    as_bytes,
    as_events,
    as_json,
    as_text,
    body_reader,
    nothing,
)
from headgate._url import CallUrl
from headgate._user_agent import headgate_version as _headgate_version
from headgate._view import ViewOptions
from headgate.breaker._policy import BreakerPolicy
from headgate.cache._policy import HttpCache
from headgate.pagination._paginated import Paginated
from headgate.ratelimit._budget import RateBudget
from headgate.ratelimit._rate import Rate
from headgate.retry._policy import RetryPolicy

#: The installed distribution's version, as ``importlib.metadata`` reads it; ``"unknown"`` for a copy not installed.
__version__ = _headgate_version()

__all__ = [
    "Auth",
    "AuthError",
    "BearerAuth",
    "Body",
    "BreakerPolicy",
    "CachedTokenAuth",
    "CallOptions",
    "CallPolicy",
    "CallUrl",
    "Client",
    "ClientError",
    "ClientTimeoutError",
    "Codec",
    "EncodedBody",
    "Expect",
    "Form",
    "HttpCache",
    "HttpOptions",
    "IdempotencyKeys",
    "Json",
    "Method",
    "Middleware",
    "Minted",
    "Multipart",
    "Next",
    "Paginated",
    "QueryParamAuth",
    "Rate",
    "RateBudget",
    "RateLimitError",
    "Raw",
    "RawContent",
    "Reader",
    "RequestOptions",
    "ResponseCheck",
    "RetryPolicy",
    "Route",
    "RouteOptions",
    "SecurityOptions",
    "SigningAuth",
    "StaticHeaderAuth",
    "Timeouts",
    "TransportError",
    "UploadContent",
    "UploadFile",
    "UploadFiles",
    "UpstreamStatusError",
    "ViewOptions",
    "Writer",
    "as_bytes",
    "as_events",
    "as_json",
    "as_text",
    "body_reader",
    "call_view",
    "decode_with",
    "nothing",
    "reader_for",
    "writer_for",
]

_rehome(__name__, globals())
