# An auth flow's own requests: exchanges

Status: proposed · 2026-11-29. For 0.17.0. The goals and anti-goals of `specs/2026-11-05-public-api-redesign-design.md`
and `specs/2026-11-27-api-second-pass-design.md` bind it.

## Why

An `Auth`'s `async_auth_flow` may yield requests of its own besides the call's: a token exchange, a JSON-RPC login to
the call's own URL, a registry's token request to the realm a 401's `WWW-Authenticate` names. On `main` (0.16.0's
code) such a request is sent as any request (`docs/auth.md:82-91`), as in 0.14.0, without the preparation a
`CachedTokenAuth` mint's hop gets (`_prepare_hop`, `src/headgate/_auth.py:293-332`). The review's scripts reproduce
each consequence on `main`:

| What happens | Reproduced by |
| --- | --- |
| A 307 from the token host re-sends the form body, a client secret, to the origin it names, trusted or not | `claims_auth.py`; the extender's x02 |
| A host the server names (a 401's `Bearer realm`) receives the secret in the body | `r2_realm_body.py` |
| A cassette records the exchange, its secret and the token, whatever form the answer takes | `r2_exchange_redaction.py`, `r2_rpc_login.py` |
| It goes out with no `timeout` and no `User-Agent`, and its failure is named as the call's | `claims_auth.py` |
| A rebuild of the call without `extensions=request.extensions` loses the call's state: two tenants' views share one cache entry, and a POST the server took is `retryable` with `sent=False` | `r2_query_rebuild.py`, `f_rebuilt_post_dropped.py` |

Probing `main` adds three. An exchange built with `headers=request.headers` carries the call's and its view's own
headers (`X-Call-Key`, `X-View-Key`) to an origin the client does not trust, since the guard knows them only from the
call's extensions. A flow's `raise_for_status()` on the token host's 401 raises `TransportError` with `retryable=True`,
named for the call (`[api.example] GET x: Client error '401 Unauthorized' ...`), and charges the API origin's breaker.
A flow that ends on its exchange hands the token host's answer back as the call's: a 503 there is `transient 503 for
GET x`, charged to the API origin.

Three ways of telling a flow's own request from the call's failed review in 0.15.0's development:

1. **By extensions alone** (whatever lacks the call's extensions is an exchange): a flow that rebuilt the call without
   them, as 0.14.0's guide allowed, became an exchange, held to its origin (its redirect to a CDN refused) and left out
   of the cassette (`f_rebuilt_call.py`, `f_cassettes.py`).
2. **By method and URL**: a JSON-RPC login, a POST to the call's own URL, was taken for the call and recorded with its
   password (`r2_rpc_login.py`).
3. **Recording exchanges with their secrets redacted**: the token survived in a gzip body, a response header, plain
   text, XML and nested JSON (`r2_exchange_redaction.py`).

No rule reads a flow's intent off its request, so the flow says it: it marks its own requests, and a request that is
neither the call's nor marked is refused, as a middleware's `call_next` already refuses a request without the call's
extensions (`src/headgate/_middleware.py:111-120`).

## Goals

1. A request a flow sends of its own is marked, in one spelling, and gets what a mint's hop gets.
2. Its credentials reach only an origin the client trusts, whichever server named its URL.
3. Every request a flow yields is the call's or an exchange; anything else fails before it is sent, naming both fixes.

## Non-goals

- A token cache for a flow of your own: that is `CachedTokenAuth`.
- Exchanges from a `SigningAuth`: its flow is final, and `sign` is synchronous.
- Recording an exchange in a cassette, redacted or not.
- Changing what a mint's hops get, but for the cache (4.5).

## Anti-goals

The two designs', unchanged: never lose a secure default or send a credential where it is not sent today; never add a
concept without removing the one it replaces; never two ways to do one thing; no deprecation shims; never fix a
finding by documenting it. Plus one: **never guess** which a request is.

## Constraints

The second pass's, unchanged: Python 3.14+, httpx2 2.16+, hishel 2; ruff with every rule, ty with every rule an error,
no suppression comments, 100% line and branch coverage, the API-surface snapshot, every exported name in the docs, the
docs' samples run, typos, and a `CHANGELOG.md` entry per change saying what to write instead. One pull request.

## The design

### 1. The marker

Three shapes were weighed.

- **A method on `Auth`**, `token = yield self.exchange(httpx2.Request("POST", url, data=form))`. Discoverable: it is
  on the base every auth subclasses, offered on `self.`, and shown where the guide teaches a flow. Typed
  `(httpx2.Request) -> httpx2.Request`, so the flow keeps httpx2's `AsyncGenerator[httpx2.Request, httpx2.Response]`,
  and `@final`, so ty reports an override. One member and no top-level name; the static auths and `SigningAuth` carry
  it unused. A mint's hops are marked by the base, so a mint writes none. Its cost: a subclass member of that name (a
  trading SDK's `exchange`) collides. One on the class is refused when the class is defined; an instance attribute
  shadows it, and the flow's first call fails with `'str' object is not callable`.
- **A module function**, `yield exchange(httpx2.Request(...))`. The same typing and reading, but found only through
  the docs and an import, as a 59th top-level name; callable outside any flow, where it means nothing; shadowed by a
  module's own `exchange`.
- **A request extension**, `extensions={"headgate.exchange": True}`. Untyped: a misspelled key is an unmarked request.
  It shares a dict with `timeout`, and publishes as API the mark a mint's hop carries privately (`AUTH_HOP`,
  `src/headgate/_auth.py:111-114`). A mint's hops carry it already.

A wrapper the flow yields (`yield Exchange(request)`, as a mint ends with `Minted`) breaks the flow's type and reaches
a bare `httpx2.AsyncClient` as an object it cannot send; it was not a candidate.

**Decision: the method, `Auth.exchange`**, named with the guide's own word ("a token exchange"):

```python
@final
def exchange(self, request: httpx2.Request, /) -> httpx2.Request:
```

It marks *request* as one the flow sends of its own and returns it. Under a headgate client the mark gets section 2;
under a bare `httpx2.AsyncClient` nothing reads it, as a `SigningAuth` signs nothing there. It raises `TypeError` for
anything but an `httpx2.Request`, named by its type alone, and `ValueError` for a relative URL, which is sent as it is,
not joined onto `base_url`; both name the flow (`RegistryAuth.async_auth_flow`), as a mint's step is refused
(`src/headgate/_auth.py:308-320`). `Auth.__init_subclass__` refuses a class that defines `exchange`, beside its refusal
of an `auth_flow` override (`src/headgate/_auth.py:379-384`). `exchange_request` (longer) and `own_request` (it says
nothing of what the request is for) were the other names.

A registry's flow reads:

```python
@override
async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
    response = yield request
    if response.status_code != 401:
        return
    realm, params = _challenge(response.headers["WWW-Authenticate"])
    token = yield self.exchange(httpx2.Request("GET", realm, params=params, headers={"Authorization": self._basic}))
    token.raise_for_status()
    request.headers["Authorization"] = f"Bearer {token.json()['token']}"
    yield request
```

with its token host trusted: `SecurityOptions(trusted_origins=frozenset({"https://auth.registry.example"}))`.

### 2. What an exchange gets

The wrapper that drives every flow (`_CallerMarking`, installed at `src/headgate/_stack.py:172`, its loop at
`src/headgate/cache/_credentials.py:150-187`) prepares an exchange with the function that prepares a mint's hop
(`_prepare_hop`) and reads its answer as a mint's is read (`_read_hop`, `src/headgate/_auth.py:269-290`). So:

1. **Held to its origin.** A redirect to any other origin, trusted or not, another port included, is refused before it
   is sent, as `ForbiddenDestinationError`, as a mint's hop's is (`src/headgate/security/_credentials.py:189-197`); one
   within its origin is followed. httpx2 sends a body again on a 307 or a 308. A flow that means to go elsewhere
   yields that request itself.
2. **Only to an origin the client trusts.** An exchange addressed to an origin that is neither `base_url`'s nor in
   `trusted_origins` is refused before it is sent, as `ForbiddenDestinationError` naming the auth class and the
   origin, whatever it carries: its headers, query and body reach no other origin, so nothing on it needs withholding
   and none of its names needs a declaration (4.3). A login to the call's own URL on `base_url`'s origin needs
   nothing. My call, over sending it there with its declared names withheld and refusing it only when it has a body: a
   withheld header sends a request whose purpose is the credential, to fail as the token host's 401; headers it copied
   from the call carry the call's and its view's own there; and each name on it, `?service=` and `?scope=` included,
   would still need a declaration. The cost: an exchange that carries no credential (an anonymous registry token)
   needs its origin trusted too.
3. **The call's timeouts and `User-Agent`.** The call's `timeout` extension unless it sets one, every phase cut to what
   the call's deadline leaves, and the call's `User-Agent`, the client's, unless it sets one
   (`src/headgate/_auth.py:323-331`).
4. **Its failures are its own.** A network failure sending it or reading its answer, and an `httpx2.HTTPStatusError`
   the flow raises from its answer (`raise_for_status()`), become the `ClientError` a mint's would (`mint_error`,
   `src/headgate/_failures.py:459-507`): `TransportError` or `ClientTimeoutError`; `AuthError` for a 401 or 403 and
   `UpstreamStatusError` for another status, retryable as the token endpoint's `x-should-retry` or the default
   statuses say, and as the call stands. Each is named for the auth class and the exchange's request,
   `[RegistryAuth] GET https://auth.registry.example/token (exchange): ...`, where a mint's reads `(token mint)`, and
   is charged to no breaker: `mint_hop_failure` and `failed_on_auth_hop` (`src/headgate/_auth.py:220-246`, read at
   `src/headgate/_client.py:1309` and `:1572`) learn the `HTTPStatusError` whose request is an exchange. Nor is the
   call's deadline passing while an exchange is in flight charged (`MINTING`, `src/headgate/_auth.py:124-127`, read at
   `src/headgate/_client.py:1591`). Its answer arrives read, up to 1 MiB, so `.json()` needs no `aread()`, and a larger
   one fails as `ResponseTooLargeError` naming it. Anything else the flow raises (a `KeyError` reading the token) is
   its own, raised as it is: unlike a mint's code, a flow's reads the call's answers too.
5. **Its sends are its own.** It leaves the call's context behind, as a mint's hop built with the call's extensions
   does (`src/headgate/_auth.py:321`), and the retry layer gives it one of its own
   (`src/headgate/_core/_context.py:176-189`, `src/headgate/retry/_transport.py:622`): none of its sends is the call's,
   so the call's `retryable`, `sent` and attempts stay as they were. It travels the client's stack as a mint's hop
   does: its rate budget, the client's retry policy (never the call's `retry=`), and its middleware, to which
   `call_view()` shows a call of its own; it emits no event and counts toward `max_redirects`.
6. **Its answer is never the call's.** httpx2 returns the last answer a flow got as the call's. A flow that ends on an
   exchange (it gives up when the token request fails, or revokes the token after the call) raises `TypeError` naming
   the flow and saying to yield the call's request after it, or to raise: `raise_for_status()` raises the exchange's
   own error.
7. **Kept out of cassettes.** While an exchange is in flight the client marks the context as a mint does
   (`MINT_IN_FLIGHT`, `src/headgate/_auth.py:116-119`), so a `CassetteFilter`'s hooks leave out its request and its
   answer (`src/headgate/testing/_recording.py:131-134`), whatever form the answer takes. Built with `replaying=True`,
   the filter raises `AssertionError` for it before vcrpy sends it on, as for an unseeded mint, and given as middleware
   refuses it by its mark (`src/headgate/testing/_recording.py:159-160`); the message says to replay under an auth
   that sends no exchange. Without `replaying=True`, vcrpy sends on to the network what the filter leaves out, as for
   a mint since 0.15.0. The recipe, since a cassette holds the API's calls:

   ```python
   # Record with a token obtained beforehand, replay with any: the filter takes Authorization out of the cassette,
   # and vcrpy matches requests without it. replaying=True fails either run on an exchange or a mint.
   auth = BearerAuth(os.environ.get("REGISTRY_TOKEN", "test-token"))
   CASSETTES = CassetteFilter(auths=(auth,), replaying=True)
   ```

   The flow's exchange itself is tested against a `FakeTransport`, which records nothing. An SDK whose auth exchanges
   takes an `auth=` for its tests; a `CachedTokenAuth` is replayed seeded, as before.
8. **A mint's hops are exchanges.** `CachedTokenAuth` marks each request its mint yields (`_prepare_hop`, called at
   `src/headgate/_auth.py:1704`), so a mint writes no marker, and one it writes changes nothing. Its hops get 1 and 3
   to 7 (6 by construction: its flow ends on the call), and in 2's place the trust they have today: the origin the
   mint addressed is trusted for the hop (`CHAIN_ORIGIN`, `src/headgate/security/_credentials.py:172-178`), so a mint
   to a token host needs no `trusted_origins`. A mint is handed the call's request and nothing of its answers
   (`src/headgate/_auth.py:1700`): its hops are addressed by its code, or by the answers of hosts its code addressed. A
   flow's exchange is often addressed from the call's answer, which the API's server chose, and the client trusts that
   server with the call, not with what the flow exchanges. The mint keeps what is its own: what a vendor SDK sends from
   inside it is left out of cassettes too, what its code raises is the token endpoint's failure (`_mint_step`,
   `src/headgate/_auth.py:1651-1667`), and that failure is shared with the calls waiting on it.

### 3. Any other request

A request a flow yields is the call's when it carries the call's context: the request the flow was handed, one built
with `extensions=request.extensions`, or a redirect's hop httpx2 built from one (`response.request`). It is an exchange
when it is marked. Anything else raises `TypeError` in `_CallerMarking`, before it is sent:

> `RegistryAuth.async_auth_flow yielded a request that is neither the call's nor an exchange: build one in the call's
> place with extensions=request.extensions, or change the call's request in place; mark a request of the flow's own
> with self.exchange(request)`

The call's request with its extensions replaced or cleared gets the middleware's other wording ("add to
`request.extensions` rather than replacing or clearing it"), and the call's request itself, marked as an exchange, is
refused too (a new request built with its extensions and marked is an exchange: decision 5). The flow is named as
`_flow_name` names it (`src/headgate/cache/_credentials.py:256-259`). It is the middleware's rule: the call's context
is the call's word for a request, and the mark the flow's.

Rejected: taking an unmarked request for the call's and giving it the call's extensions, which fixes a rebuild and
leaves every unmarked exchange as leaky as today, without a word; and taking it for an exchange (heuristic 1).

What changes for code that runs today, and what to write:

- A token exchange or login of the flow's own: `yield self.exchange(...)`, its host trusted unless it is `base_url`'s;
  or the exchange as a `CachedTokenAuth`'s `mint`, whose hops need neither.
- A request built in the call's place without its extensions (0.14.0's guide allowed it; 0.15.0's says to keep them),
  or a copy of `response.request` without its: `extensions=request.extensions`, or the request changed in place.
- The call's request with its extensions replaced or cleared: add to them.
- A flow that ends on a request of its own (a revoke after the call): that request goes outside the flow, through a
  client of its own, as a middleware's does (`src/headgate/_middleware.py:60-65`).
- A third-party flow that yields a request of its own: a flow of yours drives it and marks each such request.
- A cassette recorded with an exchange in it holds the exchange's secret: re-record it under 2.7's recipe, and rotate
  the secret.

### 4. Interactions

1. **The redirect rule** (`src/headgate/cache/_credentials.py:133-139`, `:173-178`). After a redirect that changed the
   call's method answered it, a later yield of the call's own request (carrying its extensions, with its method and
   URL) is sent as a copy of the last request of the call's the server answered. An exchange is never so replaced, and
   never counts as an answer of the call's, as a mint's hop today (`hop`, `:169`, becomes every exchange). "Whatever
   else the flow yields goes as it is" now means an exchange, or a request carrying the call's extensions with another
   method or URL (the refused GET, `response.request`, re-authenticated); anything else is refused before the rule.
2. **`SigningAuth` and `CachedTokenAuth`**, whose flows are final. A `SigningAuth`'s yields only the call's request
   (`src/headgate/_auth.py:1078-1098`). A `CachedTokenAuth`'s yields the call's request, a copy built with its
   extensions (`settled`, `src/headgate/_auth.py:653-659`), and its mint's hops, which the base marks (2.8). Neither
   can yield an unmarked request, and neither changes. `exchange` is final on `Auth` beside their finals
   (`src/headgate/_auth.py:440-460`), and the static auths and httpx2's `DigestAuth` yield the call's own request.
3. **The guard's declarations.** 0.13.3 held a flow's own request to the auth's declarations
   (`src/headgate/cache/_credentials.py:217-236`), so that a name the guard did not know could not follow it to an
   origin the client does not trust. An exchange reaches no such origin, so it is held to none, as a mint's hop is held
   to none (`:169-171`): its `X-Client-Secret` and its `?client_id=` need no declaration. The call's requests stay held
   to them.
4. **Redaction.** An exchange's URL, in its failure's message and httpx2's log line, is redacted as every URL headgate
   shows: its userinfo, the well-known secret names (`client_secret`, `password`, `assertion`, `subject_token`, ...,
   `src/headgate/_url.py:68-118`) and every declared one. An exchange needs no declaration, but a query parameter it
   sends under a name redaction does not know is declared in `credential_params` to be redacted. A cassette redacts
   nothing of an exchange: it holds none (heuristic 3).
5. **The cache.** An exchange, a mint's hop included, is sent past the cache: never looked up, never stored. A hop is
   never stored today, since the cache writes only what a call's reader accepted (`src/headgate/_client.py:862`,
   `:912`), but a GET hop is looked up (`src/headgate/cache/_transport.py:755-764`), so an entry a call stored for its
   URL would answer it. A rebuild of the call now carries the call's extensions, so the cache keeps each view's and
   call's headers apart: `r2_query_rebuild.py` with them serves each tenant its own.
6. **The retry layer.** An exchange is retried on a context of its own under the client's policy, never the call's
   `retry=`: a POST exchange is sent again after a 429, a 503 or a dropped connection only with an idempotency key, or
   when nothing of it was written, as any POST. A retry of the call's request never repeats an exchange: the flow runs
   above the retry layer, once per call.
7. **Pagination.** Each page of a walk is a call, so a flow that exchanges on every call exchanges on every page (a
   `CachedTokenAuth` mints once for the walk). A next page the server names on another origin is a call there: the
   guard withholds the call's credentials, as today, and an exchange the flow addresses from that page's URL (a
   JSON-RPC login to `request.url`) is refused, so a cursor cannot draw the password to its host; the walk raises it as
   that page's error. A walk's cassette holds its pages, never its exchanges.

### 5. Compatibility

**The release is 0.17.0**: it adds a public method and refuses code that ran, which before 1.0 is a minor release.

- **Added**: `Auth.exchange(request)`, with what an exchange gets (section 2) and its refusals of anything but a
  request and of a relative URL.
- **Security**, one entry: a flow's own request was sent as any request, so a 307 or 308 re-sent its body to the
  origin the redirect named, a server-named realm received its body, headers it copied from the call reached an
  untrusted origin, and a cassette recorded its secret and its token. A flow marks it now; an exchange goes only to a
  trusted origin, is held there and is never recorded. A cassette recorded before holds the exchange: re-record it, and
  rotate the secret it holds.
- **Changed**: section 3's refusal, with what it fixed (one cache entry for two tenants, a taken POST `retryable`) and
  what to write; 2.2's refusal of an untrusted origin, whatever an exchange carries, which ends 0.13.3's declarations
  for a flow's own request; 2.6's refusal of a flow that ends on an exchange; 2.4's answer handed over read, capped at
  1 MiB; and a replay's exchange reaching the network without `replaying=True` (2.7).
- **Fixed**: 2.3's timeouts and `User-Agent`; 2.4's naming, kinds, `retryable` and breaker, for a network failure, a
  `raise_for_status()` and a deadline; 4.5's cache, for a mint's GET hop too.

The auth guide's exchange section becomes a subsection of "Your own auth", **Requests of the flow's own**, replacing
`docs/auth.md:82-91`: section 3's rule in two sentences, the registry flow above, section 2 as a list of what an
exchange gets, and the pointer to `CachedTokenAuth` for a flow that exchanges a long-lived credential for a token. In
the same section, `docs/auth.md:45-55` holds the call's requests to the declarations and says an exchange needs none;
`docs/auth.md:93-103` lists what else a flow yields as an exchange, or the refused GET re-authenticated or copied with
its extensions. `docs/auth.md`'s `CachedTokenAuth` section says a mint's hops are exchanges whose origin is trusted;
`docs/security.md:73-77` states 2.1, 2.2 and 2.8; `docs/testing.md:366-383` states 2.7 and its recipe, dropping "is
recorded as it is sent"; `docs/design.md:34` and `:87` say "call" where they say "exchange", so the word names one
thing. The docstrings that describe today's rule follow: `Auth` (`src/headgate/_auth.py:335-359`), `CachedTokenAuth`
(`:1347-1353`), `_CallerMarking` (`src/headgate/cache/_credentials.py:119-140`), the guard's module
(`src/headgate/security/_credentials.py:33-38`) and `CassetteFilter`'s (`src/headgate/testing/_recording.py:9-12`).

### 6. Test plan

Each test fails without the change. In a new `tests/auth/test_exchanges.py`:

1. `test_exchange_marks_and_returns_the_request`, and `test_exchange_refuses_what_is_no_absolute_request` (a `str`,
   `TypeError`; `"/token"`, `ValueError`; each naming the flow).
2. `test_defining_exchange_is_refused`, and the ty probe of `tests/auth/test_final_flows.py` reporting
   `override-of-final-method` for it.
3. `test_an_exchange_is_held_to_its_origin`: a 307 or 308 to an untrusted origin, a trusted one and another port is
   refused, nothing sent there; a 307 within the origin is followed.
4. `test_an_exchange_goes_only_to_a_trusted_origin`: a realm on an untrusted origin, carrying a body, a header
   credential or nothing, is refused before it is sent; on a trusted origin and `base_url`'s it goes as written.
5. `test_an_exchanges_own_names_need_no_declaration`: `X-Client-Secret` and `?client_id=` on a trusted origin.
6. `test_an_exchange_takes_the_calls_timeouts_and_user_agent`: each cut to the deadline; its own `timeout` and
   `User-Agent` win.
7. `test_an_exchanges_answer_arrives_read_and_capped`: `.json()` without `aread()`; past 1 MiB,
   `ResponseTooLargeError` naming the auth and `(exchange)`.
8. `test_an_exchanges_network_failure_is_its_own` and `test_an_exchanges_status_error_is_its_own`: the message, the
   kind (401 `AuthError`, not retryable; 503 with `Retry-After`, retryable with its `retry_after`), and the API
   origin's breaker at 0 failures.
9. `test_a_deadline_during_an_exchange_charges_no_breaker`.
10. `test_an_exchanges_sends_are_not_the_calls`: a POST call whose exchange writes and drops leaves `retryable` and
    `sent` as the call stands; the client's policy re-sends it under the call's `retry=None`; one built with the call's
    extensions leaves the call's context behind.
11. `test_a_flow_that_ends_on_an_exchange_is_refused`: `TypeError`, the API origin's breaker at 0.
12. `test_an_unmarked_request_of_the_flows_own_is_refused`: before it is sent, the message naming the flow and both
    fixes; `test_a_rebuild_without_the_calls_extensions_is_refused`, parametrized over a request built without them,
    the call's with them replaced, cleared, and a copy of `response.request` without its; and
    `test_marking_the_calls_request_is_refused`.
13. `test_a_rebuild_with_the_calls_extensions_is_the_call`: two views' tenants get their own entries, and its dropped
    POST is not retryable, `sent=True`.
14. `test_an_exchange_is_never_sent_in_the_calls_place`: POST, 303, GET, 401, an exchange, the call; the GET goes in
    the call's place, the exchange as written.
15. `test_a_mint_needs_no_marker`: a mint that writes `self.exchange(...)` sends what one that does not sends.
16. `test_an_exchange_is_sent_past_the_cache`, for a mint's GET hop too: an entry a call stored for its URL answers
    neither.
17. `test_a_walks_page_on_another_origin_takes_no_exchange_there`: the login is refused, the password never sent.

In `tests/testing/test_cassettes.py`: `test_an_exchange_is_left_out_of_the_cassette`, over the answer forms of
`r2_exchange_redaction.py` and the JSON-RPC login; `test_an_exchange_fails_a_replay`, `replaying=True`, through the
configuration and as middleware, nothing reaching the network; and
`test_a_replay_under_an_auth_that_sends_no_exchange`, 2.7's recipe.

Rewritten, since they pin today's rule: in `tests/security/test_credential_origins.py`,
`test_an_auths_own_request_carries_its_credentials_only_to_a_trusted_origin` and
`test_a_flows_rebuild_of_the_calls_request_is_sent_as_any_request`; in `tests/testing/test_cassettes.py`,
`test_an_auths_own_exchange_is_recorded_as_sent_and_replays` and
`test_a_flows_rebuild_of_the_calls_request_is_recorded_as_the_call`; in `tests/auth/test_resend_bodies.py`,
`test_a_flow_still_sends_what_it_yields_after_a_redirected_calls_success`; and the own-request cases of
`tests/security/test_own_auth_declarations.py`. Every other test whose flow yields a request of its own marks it, or
builds it with the call's extensions.

The review's scripts, kept with the review outside the repository, are run against the branch as regression probes.
As they are, each stops with `TypeError` where it yields an unmarked exchange or rebuild, before that request is sent.
With the one edit each needs:

- `claims_auth.py`, `Exchanging`'s request marked and `login.example` trusted: every line `ok`, its five exchange
  lines included.
- `r2_realm_body.py`, the realm request marked: `ForbiddenDestinationError`; `evil.example` receives nothing.
- `r2_exchange_redaction.py`, the exchange marked and `login.example` trusted: the cassette holds no interaction with
  `login.example`, so the script's `next()` finds none.
- `r2_rpc_login.py`, the login marked: `password in cassette: False | session token in cassette: False`; the
  middleware still sees the login as a call of its own.
- `r2_query_rebuild.py`, `Versioned`'s rebuild given `extensions=request.extensions`:
  `[('tenant-A', 'tenant-A'), ('tenant-B', 'tenant-B')]`, and the call recorded.
- `f_rebuilt_post_dropped.py`, its rebuild given them: `TransportError retryable=False sent=True`.
- `f_rebuilt_call.py` and `f_cassettes.py` (heuristic 1's), their rebuilds given them: both calls sent as the call,
  the CDN redirect followed, the call recorded.

### 7. Decisions

1. **The marker is `Auth.exchange(request)`** (section 1), over a module function and a request extension.
2. **An exchange carrying no credential is refused at an untrusted origin too** (2.2). The alternative, sending one
   that is bare (no body, no header but those never a credential, no secret-named parameter), is a second rule, and
   lets a key under a name redaction does not know (`?k=`) through.
3. **A mint's hops keep the trust of the origin their mint addressed** (2.8). The alternative, every exchange only to
   `base_url`'s origin and `trusted_origins`, breaks every mint to a separate token host and makes it trust that host
   with the call's own credentials too, on a redirect or a next page there.
4. **`exchange()` in a mint is taken and changes nothing.** Refusing it makes the marker an error where every request
   is an exchange already; requiring it changes every mint for no request it could tell apart. A redundant spelling
   that does what the plain one does is taken, as `CassetteFilter` given as middleware too is.
5. **An exchange built with the call's extensions is taken, the call's context left behind**, as a mint's hop is
   (`src/headgate/_auth.py:321`): the mark says what it is, and a hop may want another of the call's extensions.
6. **A flow's `raise_for_status()` on an exchange's answer is the exchange's failure** (2.4). It is how an exchange
   usually fails, and the request httpx2 stamps on the error names it exactly; the rest of what a flow raises stays its
   own.
7. **An exchange's answer arrives read, capped at 1 MiB** (2.4), as a mint's: a flow's own `aread()` is unbounded, and
   a read that failed there would fail unnamed.
8. **The release is 0.17.0** (section 5), not 0.16.1: 0.13.3 refused code that ran in a patch release, but this adds
   a public method.

## Left to the builder

- Internal names: whether `AUTH_HOP`, `_MINTED_BY`, `MINT_IN_FLIGHT`, `MINTING`, `mint_hop_failure` and
  `failed_on_auth_hop` are renamed for what they now cover, and how the mark tells a mint's hop from a flow's exchange,
  which the guard trusts at its own origin only for the first. A mint's hop stays prepared and read by the mint
  (`src/headgate/_auth.py:1704-1705`) and passes `_CallerMarking` as it does today.
- The wording of every message, which names the flow, what it did and what to write; the generalized redirect
  refusal at `src/headgate/security/_credentials.py:193-195` covers an exchange.
- Test layout, as long as each behavior above has a test that fails without the change.
