# Security

An API client holds credentials and follows URLs it did not write: redirects, cursor URLs, links in a response body.
headgate makes the safe behavior the default and loosening it explicit.

## At a glance

| Threat | What headgate does | Your control |
| --- | --- | --- |
| :lucide-key-round: a credential sent to another host by a redirect or a link | [withholds it on every hop](#credentials-stay-on-your-origin) to an origin you did not trust | trust more origins with `trusted_origins=` |
| :lucide-arrow-down-to-line: an https page redirecting to plain http | [refuses the redirect](#redirects) | always on |
| :lucide-server-crash: a URL that reaches your internal network (SSRF) | [refuses private addresses](#the-ssrf-guard), with DNS pinning, once you turn the guard on | `block_private_hosts=True` turns it on |
| :lucide-folder-tree: a value like `../admin` rewriting the path | [escapes each value](#paths-built-from-values) as one segment | `{value:raw}` for a pre-built fragment |
| :lucide-eye-off: a token printed in a log or error | [redacts it](#redaction) as `***` in every error and event | always on |
| :lucide-package-x: a proxy or `.netrc` picked up from the environment | [ignores the environment](#hermetic-by-default) | pass `proxy=` or `ssl_context=` explicitly |
| :lucide-file-down: a huge response exhausting memory | [caps a buffered body](configuration.md#httpoptions) at 32 MiB | `max_response_bytes=` |
| :lucide-database: one user's cached answer served to another | [partitions the cache](caching.md#partitions) by credential | `Partition.SHARED` for public data |

Every hop goes through the same checks, not only the first request: each redirect, each next page and each request an
auth flow sends.

<ol class="hg-pipeline"> <li><strong>Origin check</strong><span>not your origin or a trusted one? Credentials,
<code>Authorization</code>, <code>Cookie</code> and client-wide headers are removed, and it goes out
unsigned</span></li> <li><strong>Address check</strong><span>with the SSRF guard on, every address the host resolves to
must be public, or nothing is sent</span></li> <li><strong>Pinned connect</strong><span>the connection goes to the
address that was checked, so DNS cannot swap it</span></li> <li><strong>Response check</strong><span>an https-to-http
redirect is refused, and a one-shot body is never sent twice</span></li> </ol>

## Credentials stay on your origin

Every auth declares the headers and query parameters it stamps: `auth=` takes only a `headgate.Auth`, whose
`credential_headers`, `credential_params` and `credential_identity()` say what it stamps and whose credential it is, so
a plain `httpx2.Auth` is refused when the client is built. A request hook runs before **every hop**: the
first request, each redirect, and each request an auth flow sends. On any hop addressed to an origin that is neither
`base_url`'s nor in `HttpOptions(security=SecurityOptions(trusted_origins=...))`, it removes:

- every header and query parameter the auth declares. A header's name is compared ignoring case, as HTTP compares it;
  a query parameter's exactly, case included, after decoding it: `api%5Fkey` is `api_key`, but `APIKEY` is not
  `apiKey`, so a link to another origin that echoes the key under another case carries it there. Taking every case
  would strip that origin's own parameter (a CDN's `Signature`, under an auth that declares `signature`) and break its
  signed link. [Redaction](#redaction), which changes no request, ignores case;
- `Authorization` and `Proxy-Authorization`, whatever set them, so a caller's own header does not travel either;
- `Cookie`. A client that keeps a cookie jar (`cookies=True`) then sends the cookies its jar holds for that origin,
  since the jar scopes them to their domains; a `Cookie` header you set yourself, client-wide or on a call, is not the
  jar's and stays off;
- every header set in `HttpOptions(headers=...)`, where a static key is often configured, except `User-Agent`,
  `Content-Type` and the content negotiation headers `Accept`, `Accept-Encoding` and `Accept-Language`, which name the
  client, the body and the format it wants, never a caller, and the headers that frame the request (`Host`,
  `Connection`, `Content-Length`, `Transfer-Encoding`): those go everywhere, and no auth or middleware may declare one
  (`ValueError`); a hook may set one of the first five without declaring it. Any other
  name is withheld, whatever it holds; a client-wide header another origin needs (a tracing or tenant header, say)
  needs that origin in `trusted_origins`;
- the same, for every header a view sets (`with_options(headers=...)`), and for every header a call sets itself
  (`headers=`) on a hop to another origin than the one the call named: a redirect, or a later page of a walk, whose URL
  the server chose. A call that names another origin's URL itself still sends it its own headers.

The request still goes out, unsigned, so a signed download URL on a CDN works. A credential meant for another origin
needs that origin in `trusted_origins`, written as a bare origin:

<!-- docs-test: run -->
```python
from headgate import HttpOptions, SecurityOptions

http = HttpOptions(
    security=SecurityOptions(
        trusted_origins=frozenset({"https://uploads.example.com", "https://eu.api.example.com:8443"})
    )
)
```

A [request an auth flow sends of its own](auth.md#requests-of-the-flows-own) (a token exchange, a login, marked with
`own_request`) goes only to `base_url`'s origin, a trusted one, or one its auth declares in `own_request_origins`: one
addressed to any other origin is refused before anything is sent, as `ForbiddenDestinationError` named for the auth,
since a server may have named it (a 401's realm, a next page's URL) and the request carries the auth's credential. A hop
a [`CachedTokenAuth`](auth.md#cachedtokenauth) mint yields goes to the token host its mint addresses, which needs no
declaration, since a mint addresses its token endpoint from its own configuration. Each is trusted at the origin it goes
to for itself alone: it carries there what its auth put on it, and nothing anyone else stamped, so a middleware's
credentials, and what it carries with the call's values (a copy of the call's headers: the client's, the view's, the
call's own; of a mint's hop, the call's credentials alone), are withheld there unless that origin is trusted. A request
of the flow's own carrying a credential of the call's with the call's value raises `TypeError` where its flow yields it,
unless its origin is trusted with the call's credentials; one carrying the call's `Cookie` raises it at any origin but
the call's own, trusted or not, since the jar scopes a cookie to its domain, and a mint's hop that copies the call's
`Cookie` goes without it there. A redirect off that origin, a trusted one's included, is refused before it is sent, as
`ForbiddenDestinationError` named for the auth, rather than followed unsigned: its own headers and form body (a client
secret) are credentials the guard cannot tell apart, and httpx2 sends the body again on a 307 or 308. The trusted
origins are trusted with the call's credentials, not with an auth's own, so the token host need not be among them, and
trusting it would hand it the call's: a next page the API names there would carry the call's bearer.

A body an auth's hook or flow rewrote goes to a trusted origin only, for the same reason. A flow that writes a
credential into the call's body (a JSON-RPC `auth` field) has a hop that would carry it to an origin you do not trust, a
307's or a next page's, refused before it is sent, as `ForbiddenDestinationError`; a body it only read, the caller's own
upload a body-hash signature covers, is the call's still. A [`SigningAuth`](auth.md#signingauth)'s `sign` or a
`CachedTokenAuth`'s `attach` that puts a nonce, a key, a signature or a token in the form makes a body the guard cannot
take the credential out of. A signer signs no hop to another origin, and what it writes goes out on a copy of the hop it
signs, so a hop there, a 307's or 308's included, carries the call's own request, unsigned. The body `attach` writes is
the request's own, which a 307 or 308 sends again, and `attach` stamps a call naming another origin itself too: such a
hop is refused before it is sent, as `ForbiddenDestinationError`, whatever frames the body (curl sends one no
`Content-Length` declares). A 303, whose next hop is a `GET` with no body, is followed. A credential meant for that
origin needs it in `trusted_origins`.

Every [middleware](configuration.md#middleware) declares the credentials it stamps (a key, a token) the
same way, with `credential_headers` and `credential_params`, each empty when it stamps none; `Client()` refuses one
that does not. A middleware runs inside the transport stack, after the request hook, so
the guard runs a second time below the last middleware, on every attempt of every hop, and removes what it declares
from any hop not addressed to `base_url`'s origin or a trusted one. The token host a mint addresses is trusted for
the mint's hops alone, not for a middleware's credentials: the middleware did not choose it. A
[`SigningAuth`](auth.md#signingauth) signs each attempt to a trusted origin below the rate budget, on a copy of the
hop, and the guard runs once more on that copy, so no redirect carries a signature on; a hop to an untrusted origin
goes out unsigned.

A credential set below every hop's guard would go wherever a hop goes, so the curl transport refuses one where it is
built: a `CurlOpt.HTTPHEADER`, `HTTP3_HTTPHEADER`, `COOKIE`, `USERPWD`, `USERNAME`, `PASSWORD`, `XOAUTH2_BEARER` or a
truthy `NETRC` in `AsyncCurlTransport(curl_options=...)` raises `ValueError`, since curl would add it to requests
whatever their origin, and so does a `HEADEROPT` other than `CURLHEADER_SEPARATE` (1), with which curl sends each
request's headers to the proxy too. Set a header with `HttpOptions(headers=...)` and a credential with an auth. A
proxy's own credential (`CurlOpt.PROXYUSERPWD`) goes to the one proxy, and is taken.

## Redirects

- **No downgrade.** A redirect from `https` to `http` is never followed: the 3xx becomes the call's final response and
  raises as the `UpstreamStatusError` it is, with a note naming the refused target. A next page an `https` page names
  on `http` is refused the same way, before it is sent, as `ForbiddenDestinationError`.
- **A hop limit.** `HttpOptions(max_redirects=5)` is the default. An auth flow's hops count toward it too, because
  httpx2 keeps one history per call; a client whose mint takes several hops raises it. Past it the call raises
  `TransportError` ("Exceeded maximum allowed redirects").
- **No body sent twice.** A redirect that would re-send a one-shot streamed body (a 307 or 308, or a 301 answering
  anything but a POST) is not followed; it raises as its 3xx, with a note suggesting a body factory. A 303, a 302
  answering anything but a HEAD, and a 301 answering a POST become a body-less GET, as httpx2 follows them.
- **No unbounded redirect bodies.** The body of a redirect being followed is dropped unread, so a large 302 cannot
  bypass the response size cap.
- **Off when you need it.** `HttpOptions(follow_redirects=False)`, or `follow_redirects=False` on a call, makes every
  redirect the final response: declare it with `Expect(...).on(302, ...)` or it raises.

## The SSRF guard

A client that fetches URLs it did not write (webhooks, user-supplied links, cursors from a partner) sets
`HttpOptions(security=SecurityOptions(block_private_hosts=True))`. Every hop's host is resolved and refused, as
`ForbiddenDestinationError`, when any address it resolves to is not globally routable: loopback, private, link-local,
IPv6 site-local, carrier-grade NAT, multicast, reserved or unspecified, with IPv4-mapped and NAT64 addresses judged by
the IPv4 address they reach. Nothing is sent to a refused host, and the refusal is never retried or charged to a
breaker.

The default transport **pins** each connection to the address it vetted, in the same step as connecting, so a DNS
answer that changes between the check and the connect (DNS rebinding) cannot redirect it. The request keeps its host
name, so TLS still sends it as SNI and verifies the certificate against it, and pooled connections are keyed by name.

- The curl transport (`headgate.curl.AsyncCurlTransport`) pins too: each request's host is vetted through the guard,
  and curl is handed the vetted addresses, so it never looks the name up itself. curl keeps one DNS cache and one
  connection pool for all its requests, so a curl transport serves one guard: building a second client on the same
  transport instance with a different `SecurityOptions` guard, or without the guard, raises `ValueError`. Clients with
  the same guard, given the same check and resolver objects (a Python method counts as its object and its function),
  may share it: closing one leaves it open for the others, and its curl session closes with the last
  client built on it, or when `transport.aclose()` is called; a client built on it after that raises `ValueError`,
  since it could send nothing, so build a new transport for it. A `CurlOpt.PROXY`, `PRE_PROXY`, `RESOLVE`,
  `CONNECT_TO`, `UNIX_SOCKET_PATH` or `ABSTRACT_UNIX_SOCKET` in its `curl_options` chooses the address itself, a
  `PORT` there one curl looks up for itself, and an `ALTSVC_CTRL`, `ALTSVC`, `HSTS_CTRL` or `HSTS` lets a server's
  `Alt-Svc`, or an HSTS upgrade to port 443, send a later request to an endpoint curl resolves itself, so the guard
  refuses them (`ALTSVC_CTRL` and `HSTS_CTRL` at 0, which turns them off, are not). A transport that already sent
  requests no guard vetted (through a transport of your own that wraps it) refuses a guard, since curl keeps the
  connections they opened; the other way round, a wrapper sends through a transport a guarded client bound, so its
  requests are vetted and pinned by that client's guard.
- Any other custom transport (`HttpOptions(transport=...)`) resolves names itself: every hop is still vetted before
  it is sent, but the transport's own lookup is not pinned. An attempt a [middleware](configuration.md#middleware)
  sends to an origin the guard has not admitted is vetted again below the last middleware, a retry or a hedge of it
  included, so a host a middleware sends to (a failover replica, say) is refused as the hop's own would be; so it is
  inside a test's `fake_network`, through the fake network's names. One left where the guard vetted it is not looked
  up a second time.
- The guard cannot be combined with `proxy=`, since a proxy resolves the target itself.
- `HttpOptions(security=SecurityOptions(resolver=...))` replaces the event loop's `getaddrinfo` (an `async def` of
  host and port returning addresses as text), and is accepted only with the guard on. One that is not async raises
  `TypeError` where `SecurityOptions` is built; an object whose `__call__` is async, and a `functools.partial` of an
  async function, are taken. One behind `functools.cache` or `lru_cache` is refused too, since the cache hands a
  second lookup of a name the coroutine the first one awaited: keep the answers inside the async function, or use an
  async cache, whose `__call__` is async. An answer that is not IP addresses as text, such as `getaddrinfo`'s own
  entries or a name, raises `TypeError` naming the resolver at the lookup, before anything is judged or sent. A name
  it cannot resolve raises `OSError`, such as `socket.gaierror`, which fails the call as `TransportError`, as an
  unknown name does unguarded; anything else it raises fails the call as it is, so a resolver over a DNS library whose
  errors are not `OSError` (aiodns's `DNSError`, dnspython's `NXDOMAIN`) catches them and raises `socket.gaierror`.
  Inside a test's `fake_network`, the fake network resolves every name in its place (see
  [testing](testing.md#names-inside-the-fake-network)), so a guarded SDK's tests make no DNS query.
- `SecurityOptions(check=...)` replaces the judgment of each address, a plain function of the address as text
  returning why it is refused, or `None` to admit it; one of your own is accepted only with the guard on, and an async
  one raises `TypeError` where `SecurityOptions` is built, since the guard calls it without awaiting. Every hop, over
  every transport, is judged by it. The default is `headgate.security.forbidden_reason` itself, which says why an
  address is refused (`"loopback"`, `"site-local"`, ...), so a check can decide a few addresses and defer to it for the
  rest, such as a test that reaches a loopback server (below). Any other answer, such as a `bool`, an empty or blank
  reason, or a coroutine (which is closed unrun), raises `TypeError` naming the check at the first address it judges,
  and nothing is sent. An exception the check raises fails the call as it is, never as a name that did not resolve; an
  `OSError` is a network failure, as any raised below the client is.

`Resolver` and `AddressCheck`, in `headgate.security`, are the types of the two functions. A check that admits the one
loopback address a test server listens on, and defers to the default for every other:

<!-- docs-test: run -->
```python
from headgate import HttpOptions, SecurityOptions
from headgate.security import forbidden_reason


def loopback_too(address: str) -> str | None:
    return None if address == "127.0.0.1" else forbidden_reason(address)


http = HttpOptions(security=SecurityOptions(block_private_hosts=True, check=loopback_too))
```

## Paths built from values

A t-string path escapes every interpolated value as exactly one segment:

<!-- docs-test: check -->
```python
from headgate import nothing

await client.delete(t"positions/{symbol}", expect=nothing)  # "BTC/USD" -> positions/BTC%2FUSD
```

So a value cannot change the URL's structure: `/`, `?`, `#` and whitespace are percent-encoded, a value of `.` or `..`
is sent as `%2E` or `%2E%2E` rather than resolved as a dot segment, and an empty value raises `ValueError` rather than
addressing the collection. A nested t-string splices as structure (`t"{API_PREFIX}/accounts"`, its own values still
escaped), and `{fragment:raw}` is the one explicit escape hatch for a pre-built fragment.

Only a t-string is escaped. A `str` and an absolute `httpx2.URL` are sent as they are, which is what lets a paginator
follow an absolute URL from a response: it forwards that URL as an `httpx2.URL`. A call's URL is typed
`LiteralString | Template | httpx2.URL`, so a type checker that enforces `LiteralString`, as ty and pyright do, refuses
an f-string or any other computed `str`; mypy reads `LiteralString` as `str` and lets one through. At runtime a `str` is
a `str`: a computed one is sent as written, `../admin` and all, so build a path from values as a t-string. A relative
`httpx2.URL` raises `TypeError`, since all it could do is skip the escaping (`httpx2.URL(f"items/{uid}")` with
`uid = "../admin"` reaches `/admin`), and a URL of any other kind (`None`, `bytes`) raises `TypeError` rather than being
sent as its text. A URL with a scheme and no host (`mailto:ops@api.example`, `ops:cancel`), or a host and no scheme
(`//evil.example/x`), a `str`'s or a t-string's, raises `ValueError` before anything is sent: httpx2 joined it onto
`base_url` less its scheme or its host, so `ops:cancel` reached `base_url`'s `cancel`. Write a literal path whose first
segment holds a `:` after `./` (`"./ops:cancel"`). A t-string's scheme is its literal text's alone: a value never makes
one, so `t"{operation}:cancel"` is joined as a path whatever `operation` holds.

## Redaction

Nothing headgate raises or reports carries a credential in clear:

- every URL in an error message or event has its userinfo and secret query values replaced with `***`. Secret names
  are the well-known ones (`api_key`, `token`, `access_token`, `otp`, `signature`, `X-Amz-Signature`, `session`, and
  more, compared ignoring case, `_` and `-`), one-time codes under the channel or the factor they come by among them
  (`sms_otp`, `email_otp`, `totp_code`, `2fa_code`, `mfa_token`, AWS STS's `TokenCode`, Firebase's `oobCode`), and
  an app's or a client's own secret, key or token (`api_secret`, `app_secret`, `consumer_secret`, `secret_key`,
  `access_key_secret`, `client_key`, `x-api-key`, `subscription-key`, `hapikey`, `application_key`, `app_key`,
  `auth_key`, `private_token`, `api_token`), and OAuth 1.0's `oauth_signature` and `oauth_token`, plus
  every query parameter a client's auth or middleware declares in `credential_params` (a `QueryParamAuth`'s names
  among them), registered when the client is built. Each name is listed, never matched in part, so `footprint` keeps
  its value;
- a header value the HTTP library refuses to encode is reported by the header's name, never its value;
- events carry no headers and no bodies; error messages carry a bounded snippet of an error response's body, which is
  the upstream's own text.

`QueryParamAuth` puts the key in the URL, and URLs are not secret to every tool: a tracing integration that records full
request URLs records it. Exclude such hosts from URL capture, or prefer a header. httpx2's own `HTTP Request:` log line
(INFO, on the `httpx2` logger) is redacted: importing headgate adds a filter to that logger that replaces the URL's
secret values with `***`, so a key or a query signature does not reach an application's INFO log. The filter is
process-wide: it applies to every httpx2 client in the process, not only headgate's.

## Hermetic by default

Nothing is read from the environment: no proxy variables, no `.netrc`, no `SSL_CERT_FILE`, because the HTTP client and
the default transport are built with `trust_env=False`. Cookies a response sets are neither stored nor sent back unless
`HttpOptions(cookies=True)`. TLS verification is always on; pass `HttpOptions(ssl_context=...)` for a private CA,
mutual TLS or pinning, and `proxy=` (`http`, `https` or `socks5` URL) for a proxy. `ssl_context=`, `proxy=` and
`limits=` configure the default transport, so combining any of them with `transport=` is a `ValueError`.
