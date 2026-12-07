# Auth

A client's `auth=` is a `headgate.Auth`: an `httpx2.Auth` that declares what it stamps, so the
[credential guard](security.md#credentials-stay-on-your-origin) keeps it on your origin and the
[cache](caching.md#partitions) keeps each credential's entries apart and the credential itself out of storage. httpx2
runs the flow of a static auth or a `CachedTokenAuth` once per call, above the transport stack, so a retry re-sends the
request with the credential the flow gave it; a `SigningAuth` signs every attempt afresh, below the retries. headgate
ships five (the three static ones below, `SigningAuth` and `CachedTokenAuth`); a plain `httpx2.Auth`, `httpx2.BasicAuth`
and `httpx2.DigestAuth` included, declares nothing, and `Client()` refuses it with a `TypeError`.

Every one merges without overriding: a header or parameter the call sets itself wins.

## Your own auth

An auth of your own subclasses `headgate.Auth` and declares the headers and query parameters its flow sets, each a
`frozenset` of names (empty when it sets none of that kind), and the credential they stand for:

<!-- docs-test: run -->
```python
from collections.abc import AsyncGenerator
from typing import ClassVar, override

import httpx2

from headgate import Auth


class KeyAuth(Auth):
    credential_headers: ClassVar = frozenset({"x-api-key"})
    credential_params: ClassVar = frozenset[str]()

    def __init__(self, key: str) -> None:
        self._key = key

    @override
    def credential_identity(self) -> bytes:
        return self._key.encode()

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        request.headers.setdefault("x-api-key", self._key)
        yield request
```

The flow is held to its declarations: a header or query parameter it sets that it does not declare raises `TypeError`
naming it before the request is sent, as for a `sign` or an `attach`, since the guard withholds only declared names from
an origin you do not trust. That holds for every request of the call's the flow sends: the call's own, and one it builds
in its place. A [request of the flow's own](#requests-of-the-flows-own) needs no declaration of the names it sets, since
it carries nothing but what the flow put on it, and only to an origin it may go to; nor does a `CachedTokenAuth`'s mint,
whose hops are its own requests too, each held to the origin it addresses. The flow answers only for what it sets, in
the names the client read when it was built: not for what a middleware or the guard changed on a request it sends again
after a 401, nor for `Authorization`, `Proxy-Authorization` and `Cookie`, which the guard withholds from every origin
you do not trust whatever an auth declares (httpx2's `DigestAuth` sends back the cookies a 401 sets). A subclass that
leaves a member out cannot be built, and a declaration that is not a `frozenset` of names, or whose names are all one
character long (`frozenset("x-api-key")` is a set of its letters, not one name), fails when the class is defined (or,
for a property, when the client is built). An `async_auth_flow` is an async generator, an `async def` that yields, since
httpx2 drives it: a plain `def` that returns the request, or an `async def` that never yields it, raises `TypeError`
when the class is defined. A decorator's wrapper is judged as it is: an async generator function is taken whatever it
drives, a coroutine or generator function is refused whatever it wraps, and a plain one (`functools.wraps`) is judged by
the function it wraps. `credential_identity()` returns `bytes`, the credential's secret material (`key.encode()` for a
key held as text), which a client's cache hashes, as it does a middleware's; another buffer, a `bytearray` say, is taken
as the bytes it holds. Anything else, or a `credential_identity` written as a property, raises `TypeError` naming the
class where the cache reads it, as a client with a cache is built. A base class of your own whose `__init_subclass__`
skips `super().__init_subclass__()` cuts its subclasses off from those checks, so `Client()` refuses them. A declaration
of `User-Agent`, `Content-Type` or an `Accept` header raises `ValueError` the same way, since each names the client, the
body or the format it wants, never a credential; so does one that frames the request (`Host`, `Connection`,
`Content-Length`, `Transfer-Encoding`), which httpx2 sets before an auth runs (the first two on every request, the
others on one with a body), so a signer that declared one signed none of those. A hook may set `User-Agent`,
`Content-Type` or an `Accept` header without declaring it, and leaves the ones that frame the request to httpx2; a fixed
value goes in `HttpOptions(headers=...)` or a call's `headers=` (a `User-Agent` in `HttpOptions(user_agent=...)`). The
declared query parameters are registered as secret when a client is built with the auth, so every URL headgate shows
redacts them, httpx2's own log line included. A fixed header needs no class: `StaticHeaderAuth`. Every auth class
headgate ships may be subclassed too, as `BearerAuth` subclasses `StaticHeaderAuth`: the client calls an auth through
its declarations and its async flow, `async_auth_flow`, which `SigningAuth` and `CachedTokenAuth` keep final. httpx2's
own `async_auth_flow` runs `auth_flow`, so an `auth_flow` override runs in an `Auth` subclass that writes no
`async_auth_flow`, as the `Digest` below does; every auth headgate ships writes its own, which never calls `auth_flow`,
so a subclass of one that overrides `auth_flow` raises `TypeError` when it is defined. A header computed per request
belongs in a [`SigningAuth`](#signingauth)'s `sign()`. For basic auth,
`StaticHeaderAuth({"Authorization": "Basic " + base64.b64encode(b"user:pass").decode()})`.

Once a redirect that changed the call's method (a POST a 303, a 302 or a 301 made a GET) has carried the call's request
to an answer, of any status, the server answered the call, and the call goes on as that redirected request. A flow that
then yields the call's own request again (the request it was given, or one built with its extensions, with its method
and URL), as httpx2's `DigestAuth` does on a 401 and a refresh does on a 401 or a 403, has the last request of the
call's the server answered sent in its place: a new copy of the GET as its redirect gave it, carrying the headers and
query parameters the auth declares as the yielded request carries them, but for a declared parameter the redirect's URL
already holds, which keeps the server's value: a presigned `Location`'s own `token`, say, is not replaced by the auth's.
Nothing the flow holds is edited, the GET it was handed (`response.request`) included. The POST is never sent again, so
no flow places an order twice. Whatever else the flow yields goes as it is: a request of its own, the refused GET
(`response.request`) re-authenticated, or a copy of it built with its extensions. A credential that names the POST's
method and path, as a digest does, is refused on the GET too, and that 401 is the call's `AuthError`.

Digest auth is httpx2's own flow with the declarations added, since `httpx2.DigestAuth` declares nothing:

<!-- docs-test: run -->
```python
from typing import ClassVar, override

import httpx2

from headgate import Auth


class Digest(Auth, httpx2.DigestAuth):
    credential_headers: ClassVar = frozenset({"authorization"})
    credential_params: ClassVar = frozenset[str]()

    @override
    def credential_identity(self) -> bytes:
        return b"user:pass"  # the credential's secret material, hashed for the cache, never stored


auth = Digest("user", "pass")
```

### Requests of the flow's own

Every request a flow yields is the call's, or one it marked as its own with `self.own_request(request)`; anything else
raises `TypeError` before it is sent, naming the flow and both fixes. The call's request carries the call's extensions,
which the layers below read the call from: the request the flow was handed, one built in its place with
`extensions=request.extensions`, or a redirect's hop (`response.request`). A request of the flow's own (a token
exchange, a login) is marked, `token = yield self.own_request(httpx2.Request("POST", url, data=form))`, one built with
the call's extensions included, which would otherwise be sent, counted and recorded as the call's.

A registry's flow answers a 401 with a token from the realm the challenge names, on the origin its auth declares as
its token service's, from its constructor (`own_request_origins`):

<!-- docs-test: run -->
```python
from collections.abc import AsyncGenerator
from typing import ClassVar, override

import httpx2

from headgate import Auth, Client


def challenge(header: str) -> tuple[str, dict[str, str]]:
    """Return a Bearer challenge's realm and its other parameters (service, scope)."""
    pairs = (part.strip().partition("=") for part in header.removeprefix("Bearer ").split(","))
    params = {name: value.strip('"') for name, _, value in pairs}
    return params.pop("realm"), params


class RegistryAuth(Auth):
    credential_headers: ClassVar = frozenset({"authorization"})
    credential_params: ClassVar = frozenset[str]()

    def __init__(self, basic: str, *, token_service: str) -> None:
        self._basic = basic
        self._token_service = token_service  # the realm's origin, from configuration

    @property
    @override
    def own_request_origins(self) -> frozenset[str]:
        return frozenset({self._token_service})

    @override
    def credential_identity(self) -> bytes:
        return self._basic.encode()

    @override
    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        response = yield request
        if response.status_code != httpx2.codes.UNAUTHORIZED:
            return
        realm, params = challenge(response.headers["WWW-Authenticate"])
        login = httpx2.Request("GET", realm, params=params, headers={"Authorization": self._basic})
        token = yield self.own_request(login)
        token.raise_for_status()
        request.headers["Authorization"] = f"Bearer {token.json()['token']}"
        yield request


registry = Client(
    base_url="https://registry.example",
    auth=RegistryAuth("Basic dXNlcjpwYXNz", token_service="https://auth.registry.example"),
)
```

A request of the flow's own gets what a [`CachedTokenAuth`](#cachedtokenauth) mint's hop gets:

- **Only to an origin it may go to, and trusted there for itself.** It goes to `base_url`'s origin, a trusted one, or
  one its auth declares in `own_request_origins` (a `frozenset` of origins, written as `trusted_origins` takes them, as
  a class attribute or a property, checked where the client is built); one addressed to any other origin is refused
  before anything is sent, as `ForbiddenDestinationError` named for the auth and the request, since a server may have
  named that origin (a 401's realm, a next page's URL) and the request carries the auth's credential. At the origin it
  goes to it carries its headers, its query and its body, so none of its names needs a declaration, but nothing anyone
  else stamped: a middleware's credentials are withheld there unless that origin is trusted, and so is every header with
  the call's value (a copy of the client's, the view's or the call's own headers), even one the flow set itself, since
  nothing tells a value the flow set from one it copied. One carrying a credential of the call's (a name the auth
  declares, or `Authorization`, `Proxy-Authorization` or `Cookie`, with the call's value, as `headers=request.headers`
  copies it) raises `TypeError` where it is yielded: build its headers fresh. An origin trusted with the call's
  credentials (`base_url`'s, or one of `trusted_origins`) may have them, as a refresh endpoint that wants the call's
  token does, but for the call's `Cookie`, which goes to the call's own origin alone, since the jar scopes a cookie to
  its domain.
- **No redirect off that origin.** One within it is followed; one to any other origin, a trusted one's included, is
  refused before it is sent, as `ForbiddenDestinationError` named for the auth and the redirected request, since
  httpx2 sends a body again on a 307 or a 308. Under `follow_redirects=True`, the default, httpx2 follows a redirect
  before the flow sees it; a flow that means to follow one has the call made with `follow_redirects=False`, which hands
  it the 3xx, and yields the redirected request itself, marked with `own_request`, to an origin it may go to.
- **The call's timeouts and `User-Agent`**: the call's `timeout` extension unless it sets one, every phase cut to what
  the call's deadline leaves, and the client's `User-Agent` unless it sets one. `own_request()` sets its `Host` to its
  own URL's, so one copied from the call's headers names the host it goes to.
- **Its answer read**, up to 1 MiB, so `.json()` needs no `aread()`; a larger one fails as `ResponseTooLargeError`.
- **Failures of its own.** A network failure on it, and a `raise_for_status()` on its answer, become the `ClientError`
  a mint's would, named for the auth and the request (`[RegistryAuth] own request failed for GET
  https://auth.registry.example/token?service=***&scope=***`), never the call's. Its parameters need no declaration,
  so its URL is shown with every query value redacted, in an error's message and `url` and in httpx2's log line. The
  API origin's breaker counts a failure only when the request went to that origin, as the call's send would count.
- **Sends of its own**, retried under the client's retry policy, never the call's `retry=`, and none of them a send of
  the call's, so the call's `sent` and `retryable` stay as they were. A middleware sees each attempt as a call of its
  own, and no observer sees an event for it.
- **No cache and no cassette**: it is never looked up nor stored, and a `CassetteFilter` refuses it, recording or
  replaying ([testing](testing.md#recorded-cassettes)).

A flow that ends on its own request raises that request's error (`if token.status_code != 200: return` raises the
token host's status), or `TypeError` after its success, since httpx2 would take that request's answer for the call's:
yield the call's request after it.

A body the flow writes on a request of the call's, rather than on one of its own (a credential in a JSON-RPC body),
goes only to `base_url`'s origin and the trusted ones: a hop that would carry it elsewhere, a 307's or a next page's,
is refused before it is sent, as `ForbiddenDestinationError`. One the flow only read keeps the call's bytes, so it
is not held so: a body-hash signature over the caller's upload (`await request.aread()`, or
`requires_request_body = True`) lets the upload follow the API's 307 to a storage origin.

What the flow's own code raises is raised as it is: no `OSError` it raises becomes a `TransportError`, nor counts
against a breaker, and neither does an httpx2 error on a request the flow did not send, a vendor library's. An httpx2
error on a request the flow sent is that request's failure: a body that drops while the flow reads the call's answer
(`await response.aread()`, or `requires_response_body = True`), or the `ProtocolError` httpx2's `DigestAuth` raises
for a malformed challenge, is the call's network failure, judged by the call and counted by its origin's breaker; a
`raise_for_status()` is the failure of the request it names, its own request's, as above, or the call's answer, which
the call then reads through its `expect=` as if the flow had ended on it. What a vendor library sends from inside the
flow through a client of its own is left out of a recording, as a mint's vendor request is, and the call's deadline
passing while the flow's code runs or its own request is in flight counts against no breaker. A flow that drives a
`CachedTokenAuth`'s flow (one adding a tenant header on top) sends that auth's mint hops as hops, whichever flow yields
them. A flow that exchanges a long-lived credential for a token is better written as a `CachedTokenAuth`, whose `mint`
caches the token, refreshes it before it expires, and mints once for the calls that wait on it.

## Static credentials

<!-- docs-test: run -->
```python
from headgate import BearerAuth, QueryParamAuth, StaticHeaderAuth

bearer = BearerAuth(api_key)
api_key_header = StaticHeaderAuth({"x-api-key": api_key})
query_key = QueryParamAuth({"api_key": api_key})
```

Each stamps something: an empty mapping raises `ValueError`, so a builder with no key configured passes `auth=None`.
An empty or blank value (the unset environment variable) raises it too, naming its header or parameter, as
`BearerAuth` does for an empty or blank token. `BearerAuth` also refuses a token that already starts with `Bearer `,
which it adds itself.
`QueryParamAuth` registers its parameter names as secret, so they are redacted from every error message and kept out of
the cache; prefer a header where the provider allows one (see [security](security.md#redaction)).

## SigningAuth

For a provider that signs every request with a long-lived key: a JWT bound to the method and path, an HMAC or Ed25519
signature over a timestamp and the body. A subclass supplies the signer, `sign(request, now)`, and declares what it
sets; the base class gives it:

- **every send signed afresh**, inside the retry layer. Each attempt is signed as it leaves the rate budget: after the
  last [middleware](configuration.md#middleware), the cache and the rate-limit wait, just before it goes to the network.
  A retry or a hedge carries a signature of its own, and so does a request that queued behind a tight budget, so a
  short-lived one (a timestamp checked to 30 s) expires neither across the backoff nor in the queue. A cache hit is
  not signed, since it is not sent. The signature is applied before the
  [credential guard](security.md#credentials-stay-on-your-origin) runs again, so a redirect hop to an origin you do
  not trust goes out without it;
- **the body, read**, so the signature can cover `request.content`;
- **a caller's signature left alone.** A request that already carries any of the signed headers or parameters is sent
  as it is, on every attempt;
- **one re-send on a 401**, signed afresh, and never a loop. A 401 to a request sent without its signature (to an
  origin the credential guard withheld it from) is not re-sent, nor one to a redirect that changed the method (a POST
  a 303, a 302 or a 301 made a GET): the server answered the call's request, so the 401 is the call's result, raised as
  `AuthError`, where sending the POST again would repeat it. A redirect that keeps the method and body (a 307, a 308,
  a GET's) is re-sent as before.

<!-- docs-test: run -->
```python
import hashlib
import hmac
from typing import ClassVar, override

import httpx2

from headgate import SigningAuth


class ExchangeAuth(SigningAuth):
    credential_headers: ClassVar = frozenset({"X-Api-Key", "X-Timestamp", "X-Signature"})

    def __init__(self, api_key: str, secret: bytes) -> None:
        self._api_key, self._secret = api_key, secret

    @override
    def sign(self, request: httpx2.Request, now: float) -> None:
        timestamp = str(int(now))
        message = timestamp.encode() + request.method.encode() + request.url.raw_path + request.content
        request.headers["X-Api-Key"] = self._api_key
        request.headers["X-Timestamp"] = timestamp
        request.headers["X-Signature"] = hmac.new(self._secret, message, hashlib.sha256).hexdigest()

    @override
    def credential_identity(self) -> bytes:
        return self._secret
```

- `now` is the attempt's wall-clock time in Unix seconds, read from the client's timing, so a signer given to a client
  built under `TestClock.install()` signs on the test clock, wherever the signer itself was built. Sign with it, not
  `time.time()`.
- `sign` replaces what an earlier call set, since it runs once per attempt, and again on the re-send after a 401. An
  exception it raises surfaces from inside the retry layer as it was raised: the attempt counts (observers see an
  `AttemptFinished` with its type as the error), the request is not sent, and it is not retried. An `httpx2.HTTPError`
  or an `OSError` is the exception: the retry layer takes it for a failed send and judges it as one.
- A `SigningAuth` signs only when it is the client's own `auth=` under a headgate client. Given to a bare
  `httpx2.AsyncClient`, or wrapped inside another `httpx2.Auth`, its requests go out unsigned, and a 401 is not
  re-sent.
- `credential_headers` and `credential_params` declare what `sign` sets, the same two names every auth and middleware
  declares with, so the credential guard withholds exactly those from an origin you do not trust, and the cache keeps
  them out of storage. A subclass that declares neither fails when it is defined. Signed parameters are registered as
  secret, so error messages redact them. A `sign` that sets a header or parameter it does not declare raises
  `TypeError` naming it, before the request is sent; the same holds for a `CachedTokenAuth`'s `attach`. A header that
  is never a credential (`User-Agent`, `Content-Type`, the `Accept` headers) needs no declaration, and one that frames
  the request (`Host`, `Connection`, `Transfer-Encoding`) is httpx2's: setting or changing it raises `TypeError`. The
  client frames a body `sign` rewrites (a fresh nonce in a form) with its `Content-Length`; a `Content-Length` that
  `sign` sets must be the length of the body sent, or it raises `TypeError` saying both, and a chunked upload takes
  none. `sign` signs a hop to `base_url`'s origin or a trusted one, and runs again on each redirect hop there, each
  time on a copy of the request the call made: what it writes, headers and body, goes out on that copy alone, so a
  retry, a hedge and a redirect hand it the call's own request. A hop to any other origin goes out as the call made
  it, unsigned, a 307's or 308's too: nothing `sign` wrote goes there.
- `skips(request)` says a request is sent unsigned: by default, one already carrying a signed header or parameter.
  Override it for requests that need no signature, such as a provider's public reads.
- `sign` and `skips` are the hooks. The flow, `async_auth_flow`, is final: it holds the guarantees above, so a subclass
  that overrides it fails when it is defined, and ty reports `override-of-final-method`. A header every request needs,
  such as a tenant id, belongs in a [middleware](configuration.md#middleware).
- `credential_identity()` names the key for the cache partition. By default each instance is its own identity; return
  the key's secret material (hashed, never stored) to let instances holding the same key share entries.

### Rewriting the body

A `sign` that changes the body (a nonce or a timestamp in a form) builds the new body's bytes, sets them as the
request's stream, `request.stream = httpx2.ByteStream(body)`, and signs those bytes. It does not sign `request.content`
after that: httpx2 keeps the body the request was built with there, and setting the stream leaves it as it was, so a
signature over it covers bytes the wire does not carry. `sign` leaves `Content-Length` out: the client sets it to the
length of the body the request sends.

<!-- docs-test: run -->
```python
import hashlib
import hmac
import secrets
from typing import ClassVar, override

import httpx2

from headgate import SigningAuth


class FormNonceAuth(SigningAuth):
    credential_headers: ClassVar = frozenset({"X-Signature"})

    def __init__(self, secret: bytes) -> None:
        self._secret = secret

    @override
    def sign(self, request: httpx2.Request, now: float) -> None:
        body = request.content + b"&nonce=" + secrets.token_hex(16).encode()
        request.stream = httpx2.ByteStream(body)
        request.headers["X-Signature"] = hmac.new(self._secret, body, hashlib.sha256).hexdigest()
```

An `attach` that puts the token in the body writes it the same way, and leaves `Content-Length` to the client too.

## CachedTokenAuth

For a provider that mints short-lived tokens over the network. A subclass supplies the mint; the base class gives
it:

- **one mint at a time.** Concurrent requests that need a token wait for a single mint instead of each firing one.
  When that mint fails, every request that waited for it fails with the same error, rather than each trying again in
  turn; a request that starts later mints afresh;
- **refresh before expiry**, `refresh_margin` (120 s, a class attribute a subclass may set, `refresh_margin = 30.0`)
  before the token expires, or at half its life when that is shorter, because a token expiring mid-flight fails a
  request that may be a write. The cache reads the class's, so one set on an instance (`self.refresh_margin = 30.0`)
  raises `TypeError` as each call through the auth starts, before a token is minted, and at `seed()`, and a margin given
  to the class after it is defined is checked there too. A refresh that fails while the held token has not expired yet
  sends that token instead of failing the call;
- **one re-mint on a 401**, for a token revoked early, and never a loop. A token minted in the last 60 seconds is not
  re-minted: a 401 on it is a permissions problem, which reaches the caller as the `AuthError` it is. Nor is a token
  re-minted for a 401 to a request sent without it, such as a call to an origin you do not trust, where the credential
  guard withheld it. The re-sent 401's body is dropped unread, and the call's body is re-sent only if it can be: a
  one-shot stream (`body=Raw(...)` of an async iterable) is streamed as it is produced, never held in memory, so its
  401 reaches the caller and the next call mints a new token. Give `Raw` a factory to have it re-sent. The same goes for
  a 401 to a redirect that changed the method (a POST a 303, a 302 or a 301 made a GET), as for a
  [`SigningAuth`](#signingauth): the server answered the call's request, so it is not sent again. When the re-mint
  gives no token, because it fails or the call's deadline or a cancellation cuts it short, the rejected token is
  dropped too, so a call that starts later mints first rather than sending it again: during a token endpoint's outage,
  each call then fails on the mint alone. A 401 the token did not deserve is then not survived by the held token: the
  next call needs the token endpoint.

The mint is the subclass's `mint(request)`: an async generator that yields the requests the mint needs, each an
[request of its own](#requests-of-the-flows-own) the auth marks itself, so they travel through the owning client's own
stack (its transport, rate budget, retries, error mapping and, in a test, `fake_network`), and ends by yielding
`Minted(token, lifetime)`:

<!-- docs-test: run -->
```python
from collections.abc import AsyncGenerator
from typing import override

import httpx2
import msgspec

from headgate import CachedTokenAuth, Minted
from headgate.msgspec import decode


class Token(msgspec.Struct, frozen=True):
    access_token: str
    expires_in: float


class PartnerAuth(CachedTokenAuth):
    def __init__(self, client_id: str, client_secret: str) -> None:
        self._form = {"grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret}

    @override
    async def mint(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request | Minted[str], httpx2.Response]:
        response = yield httpx2.Request("POST", "https://login.partner.example/token", data=self._form)
        response.raise_for_status()
        token = decode(response.content, Token)
        yield Minted(token.access_token, token.expires_in)
```

The base class has no constructor to call: its token cache is made on first use, so `__init__` sets only your
own state. A mint that makes no request of its own, such as one that calls a vendor SDK, yields only the `Minted`:
`yield Minted(await vendor.fetch_token(), 3600.0)`. Each request a mint yields is sent as it is, not joined onto
`base_url`, so its URL is absolute: a relative one raises `ValueError` naming the mint. A step that is neither a request
nor a `Minted`, such as the token alone or a tuple of it and its lifetime, raises `TypeError` naming its type, and
so does `self.own_request()` in a mint, since each request it yields is its own already. A subclass without a `mint`
cannot be built.
[`examples/orders_client.py`](https://github.com/kelsayed17/headgate/blob/main/examples/orders_client.py) has a complete
one. What the flow can count on:

- **Each response arrives read**, so `.content`, `.text` and `.json()` work on it. It is read up to 1 MiB,
  decompressed, a cap no option sets; a larger one fails the mint with `ResponseTooLargeError`.
- **Each hop is sent with the call's timeouts** unless it sets a `timeout` extension of its own, and every hop's
  timeouts are cut to what the call's deadline leaves, so a token host that never answers cannot hold the call (or
  the other calls waiting for the token) past it.
- **Each hop's sends are its own**, retried under the client's own retry policy and none of them a send of the call's,
  even one built with the call's extensions (`mint` is handed the call's request for a hop that wants one of them):
  a token endpoint's 200 does not make a POST that then cannot connect count as sent.
- **Each hop carries the call's `User-Agent`**, the client's (`HttpOptions(user_agent=...)` first), unless it sets
  one itself: httpx2 adds a client's headers only to the requests it builds, and a provider such as GitHub refuses a
  request without one.
- **Each hop is retried under the client's own retry policy**, `CallPolicy(retry=)`, not the call's: a call's
  `retry=None` does not reach its mint. A token request is a POST, so it is re-sent after a 429, a 503 or a dropped
  connection only when it carries an idempotency key (`headers={"Idempotency-Key": ...}` on the request the flow
  yields: `CallPolicy(idempotency=)` keys the client's calls, not a mint's hops) or nothing of it was sent, as any POST
  is. Without one, a 429 or a 503 is not re-sent: it fails the mint, and the call that needed the token with it.
- **Each hop goes through the client's middleware**, which sees it in `call_view()` as a call of its own (the hop's
  method and URL, `remaining=None`), and no observer sees an event for it: its time is part of the call's.

Each hop counts toward `HttpOptions.max_redirects`, because httpx2 keeps one history per call; a mint of several hops
needs a higher limit. A hop is trusted at the origin it addresses, for what the mint put on it, and needs no
declaration (`own_request_origins` is for a flow's own requests): a mint addresses its token endpoint from its own
configuration, never from the call's request, whose URL a server may have named (a next page on another origin), while
a flow's own request often answers a server's challenge. A hop may carry the mint's credentials there, and to the
redirects it answers with on that origin, and nowhere else: a redirect to any other origin, a trusted one's included,
is refused before it is sent, as `ForbiddenDestinationError` named for the auth and the redirected hop, since a client
secret in the hop's own headers or form body would go with it. What a hop copied of the call's credentials (its
`Authorization`, the bearer a 401 refused on a re-mint, its `Cookie`, a name the auth declares) is withheld there, as a
middleware's credentials are, unless that origin is trusted, and its `Cookie` unless that origin is the call's own,
trusted or not, since the jar scopes a cookie to its domain: the hop goes without it. A header the mint sets to the
value the client sets everywhere (a provider's `X-Client-Id`) goes. A mint that means to follow a redirect has the call made with
`follow_redirects=False`, which hands it the 3xx, and yields the redirected request itself. Its URL is shown with every
query value redacted, as a request of a flow's own is.

A failed mint is reported as the token endpoint's failure, never the API call's: a `raise_for_status()` becomes
`AuthError` (401, 403) or `UpstreamStatusError`, a network failure (in the send or reading the body) `TransportError`,
an oversized token response `ResponseTooLargeError`, and an unreadable one (a body that is not the expected shape, a
response read out of order, an ambiguous cookie) `ResponseParseError`, each naming the auth class and the token
endpoint. The API host's breaker records nothing for it, unless the hop went to the API's own origin, where its
failure counts as the call's send would. A token endpoint's status is `retryable` when the default
retry policy would re-send it, as the endpoint's `x-should-retry: true` or `false` says, as on any call, else when it
is one of the policy's `statuses` (408, 425, 429, 500, 502, 503, 504); any other (a 401, a 403, a 404, a 501) is not.
That holds while the call is still safe to send again, as any error's `retryable` does: nothing of it was sent, or the
server refused it with a 401 before a re-mint, or its method is idempotent, or it carries an idempotency key you gave
it. A call a server may have processed before its re-mint failed (a POST answered 503, then 401 on its retry) is not
retryable, whatever the endpoint answered. A 429's or a 503's `Retry-After`
is its `retry_after`, as no other status gives that header a meaning. A call that starts after the failure mints
afresh, so a retry around the call mints again. An unreadable response names the hop it came back to and
the key it lacked: `unreadable token response for POST https://login.partner.example/token: missing key 'access_token'`.
`Minted` refuses an empty or blank token, so an endpoint that answers an empty `access_token` fails the mint the same
way, and no call goes out with `Bearer ` alone. So does a lifetime that is no number above 0, an `expires_in` the
endpoint sent as `null` or as text included, and a credential `reject_credential_rotation` refuses as no `str`: the
calls waiting on that mint share its error, and a refresh inside the margin sends the held token instead.

### Other credential shapes

- `attach(request, token)` decides how a token is put on a request (`Authorization: Bearer` by default). A subclass that
  overrides it declares the headers it sets in `credential_headers` and the query parameters in `credential_params` (for
  a provider that takes `?access_token=`), not both empty, or the class definition fails: an undeclared credential would
  follow a request anywhere. The default declares `frozenset({"authorization"})`, and a class that keeps the default
  `attach` must keep `authorization` in its declaration, or the class definition fails: a 401 re-mints only for a
  request that carried a declared name. The parameters are withheld from untrusted origins like the headers, a 401 to a
  request carrying one re-mints, and error messages redact them. An `attach` that puts the token in the form body (an
  `access_token` field) [rewrites it](#rewriting-the-body) as a `sign` does, leaving its `Content-Length` to the
  client, and that body goes to a trusted origin only, as a signer's does. A 401 to a request whose body carried the
  token re-mints, when `attach` set no declared header or parameter, and the re-send attaches to the call's own body
  again.
- `skips(request)` says a request needs no token (by default, one that already carries a token header or parameter).
- `mint`, `attach` and `skips` are the hooks. The flow, `async_auth_flow`, and `reject_credential_rotation` are final:
  a subclass that overrides either fails when it is defined, and ty reports `override-of-final-method`. A header every
  request needs belongs in a [middleware](configuration.md#middleware).
- `seed(Minted(token, lifetime))` caches a token obtained elsewhere, such as one restored from storage or a test's fixed
  bearer.
- `CachedTokenAuth[TokenT]` is generic in the token's type, `str` by default. The default `attach` sends only a `str`,
  so a subclass whose token is another type (`CachedTokenAuth[dict[str, str]]`) overrides `attach`; one that does not
  fails when it is defined, or, when a generic subclass binds the type further down, at its first call.
- `credential_identity()` names the long-lived credential for the cache partition. By default each instance is its own
  identity; return the client id and secret (hashed, never stored) to let instances holding the same credential share
  entries. Never return the short-lived token, which changes on every refresh.
- `self.reject_credential_rotation(returned, configured, setting=...)`, called from your `mint`, raises
  `ClientConfigurationError` when a token endpoint hands back a replacement for the long-lived credential, which an
  in-memory cache cannot persist.

### A token and a signature

One auth cannot be both: a class of `CachedTokenAuth` and `SigningAuth` is refused where it is defined, since each runs
a flow of its own. Subclass `CachedTokenAuth` for the token, and sign each attempt in a
[middleware](configuration.md#middleware), which sees the token on the request and declares what it sets. A middleware
runs before the rate budget's wait, where a `SigningAuth` signs after it, so a signature that is valid for less time
than a call may queue (under a tight `Rate`, or a provider's pause) needs a rate the queue stays short under, or a
longer validity.
