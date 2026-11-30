# An auth flow's own requests: exchanges

Status: proposed · 2026-11-29, revised after review. For 0.17.0. The goals and anti-goals of
`specs/2026-11-05-public-api-redesign-design.md` and `specs/2026-11-27-api-second-pass-design.md` bind it.

## Why

An `Auth`'s `async_auth_flow` may send requests of its own besides the call's: a token exchange, a JSON-RPC login to
the call's own URL, a registry's token request to the realm a 401's `WWW-Authenticate` names, a vendor library's
request from inside the flow. On `main` (0.16.0's code) a request the flow yields is sent as any request
(`docs/auth.md:82-91`), as in 0.14.0, without the preparation a `CachedTokenAuth` mint's hop gets (`_prepare_hop`,
`src/headgate/_auth.py:293-332`), and what the flow's own code sends or raises is taken for the call's. Each row was
reproduced on `main`; the test in section 6 that pins it fails there:

| On `main` | Pinned by |
| --- | --- |
| A 307 from the token host re-sends its form body, a client secret, to the origin it names, trusted or not (the extender's x02) | `test_an_exchange_is_held_to_the_trusted_origins` |
| A host a server names (a 401's `Bearer realm`) receives the secret in the body; an exchange built with `headers=request.headers` carries there the call's and its view's own headers, and the call's `Host` | `test_an_exchange_goes_only_to_a_trusted_origin` |
| A body the flow wrote on the call's request (Zabbix's `auth` field; a login built with `extensions=request.extensions`) follows a 307 or a next page to any origin | `test_a_body_the_flow_wrote_goes_only_to_a_trusted_origin` |
| A cassette records the exchange, its secret and the token, whatever form the answer takes, and what a vendor library sends from inside the flow | `test_an_exchange_fails_a_recording_and_a_replay`, `test_a_flows_own_code_is_left_out_of_the_cassette` |
| An exchange goes out with no `timeout` and no `User-Agent` | `test_an_exchange_takes_the_calls_timeouts_and_user_agent` |
| Its failure is the call's: a refused connection is `[api.example] GET x: refused`, and a flow's `raise_for_status()` on the token host's 401 a `TransportError` with `retryable=True` | `test_an_exchanges_failure_is_its_own` |
| A flow that gives up on a failed exchange hands the token host's answer back as the call's (`transient 503 for GET x`) | `test_a_flow_that_gives_up_raises_the_exchanges_error` |
| An `OSError` the flow's own code raises (a key file that is missing) is a `TransportError`, `retryable=True`, charged to the API origin's breaker | `test_what_a_flows_own_code_raises_is_its_own` |
| The breaker is charged by order, not by origin: once the call's own send went out (a 401's realm) an exchange's failure is charged to the API origin, whichever host failed; before it, nothing is, so an API whose own token endpoint is down never opens its breaker | `test_an_exchange_is_charged_by_its_origin` |
| A rebuild of the call without its extensions loses the call's state: two tenants' views share one cache entry, and a POST the server took is `retryable` with `sent=False` | `test_a_rebuild_without_the_calls_extensions_is_refused` |

Three ways of telling a flow's own request from the call's failed review in 0.15.0's development. **By extensions
alone** (whatever lacks the call's extensions is an exchange): a rebuild of the call without them, as 0.14.0's guide
allowed, became an exchange, its redirect to a CDN refused and the call left out of the cassette. **By method and
URL**: a JSON-RPC login, a POST to the call's own URL, was taken for the call and recorded with its password.
**Recording exchanges with their secrets redacted**: the token survived in a gzip body, a response header, plain text,
XML and nested JSON. `test_a_rebuild_with_the_calls_extensions_is_the_call` and
`test_an_exchange_fails_a_recording_and_a_replay` pin each lesson.

No rule reads a flow's intent off its request, so the flow says it: it marks its own requests; a request that is
neither the call's nor marked is refused, as a middleware's `call_next` refuses one without the call's extensions
(`src/headgate/_middleware.py:111-120`); and what the flow's own code does is the flow's.

## Goals

1. A request a flow sends of its own is marked, in one spelling, and gets what a mint's hop gets.
2. Its credentials, and any the flow writes into the call's body, reach only an origin the client trusts, whichever
   server named the URL.
3. Every request a flow yields is the call's or an exchange, and anything else fails before it is sent, naming the
   fix; what the flow's own code sends or raises is never taken for the call's.

## Non-goals

- A token cache for a flow of your own: that is `CachedTokenAuth`.
- Exchanges from a `SigningAuth`: its flow is final, and `sign` is synchronous.
- Recording an exchange in a cassette, redacted or not.
- A credential a middleware writes into a body (open question 2).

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

Four shapes were weighed.

- **A method on `Auth`**, `token = yield self.exchange(httpx2.Request("POST", url, data=form))`. Found on `self.` and
  where the guide teaches a flow; typed `(httpx2.Request) -> httpx2.Request`, so the flow keeps httpx2's
  `AsyncGenerator[httpx2.Request, httpx2.Response]`; one member and no top-level name, which the static auths and
  `SigningAuth` carry unused. An override that does not mark is refused at the yield (section 3); an instance
  attribute named `exchange` shadows it and fails at the flow's first call (`'str' object is not callable`).
- **A module function**, `yield exchange(httpx2.Request(...))`: the same typing, found only through the docs and an
  import, as a 59th top-level name, callable outside any flow, and shadowed by a module's own `exchange`.
- **A request extension**, `extensions={"headgate.exchange": True}`: untyped (a misspelled key is an unmarked
  request), beside `timeout` in one dict, and it publishes the mark a mint's hop carries privately (`AUTH_HOP`,
  `src/headgate/_auth.py:111-114`).
- **A `Request` subclass**, `yield Exchange("POST", url, data=form)`: typed, and sent as it is by a bare httpx2
  client, but a public class that mirrors `httpx2.Request`'s constructor, a request a library built must be copied
  into, and httpx2 builds each redirect from it as a plain `httpx2.Request`, so its hops need the extension anyway.

A wrapper the flow yields (`yield Exchange(request)`, as a mint ends with `Minted`) reaches a bare httpx2 client as an
object it cannot send; it was not a candidate.

**Decision: the method, `Auth.exchange`**, named with the guide's own word ("a token exchange"):

```python
def exchange(self, request: httpx2.Request, /) -> httpx2.Request:
```

It marks *request* as one the flow sends of its own and returns it; under a bare `httpx2.AsyncClient` nothing reads
the mark, as a `SigningAuth` signs nothing there. It sets the request's `Host` to its URL's, so one copied from the
call's headers does not name the API's host to the token host. It raises `TypeError` for anything but an
`httpx2.Request` (a subclass is one), named by its type alone; for a `Content-Length` or a `Transfer-Encoding` that
does not frame its own body (one copied from the call's headers); and while a `CachedTokenAuth` mints, since a mint's
hops are exchanges already (2.8). It raises `ValueError` for a relative URL, which is sent as it is, not joined onto
`base_url`. Each names the flow (`RegistryAuth.async_auth_flow`), as a mint's step is refused
(`src/headgate/_auth.py:308-320`). `exchange_request` (longer) and `own_request` (it says nothing of what the request
is for) were the other names.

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

1. **Held to the trusted origins.** A redirect to `base_url`'s origin or one in `trusted_origins` is followed (a token
   host that redirects by region); one to any other origin, another port included, is refused before it is sent, as
   `ForbiddenDestinationError`, as a mint's hop's redirect off its origin is
   (`src/headgate/security/_credentials.py:189-197`). httpx2 sends a body again on a 307 or a 308.
2. **Only to an origin the client trusts.** An exchange addressed to an origin that is neither `base_url`'s nor in
   `trusted_origins` is refused before it is sent, whatever it carries, as `ClientConfigurationError` naming the auth,
   the exchange's request and the origin, and saying to add the origin to `trusted_origins` if it is the token host
   the flow means to use. The client's own configuration lacks the host, so it is our setup, not the caller's input;
   the condition is there because a server may have named it. Its headers, query and body reach no other origin, so
   nothing on it needs withholding and none of its names needs a declaration (4.3); a login to the call's own URL on
   `base_url`'s origin needs nothing. My call, over sending it there with its declared names withheld and refusing it
   only when it has a body: a withheld header sends a request whose purpose is the credential, to fail as the token
   host's 401; headers it copied from the call carry the call's and its view's own there; and each name on it,
   `?service=` and `?scope=` included, would still need a declaration. The cost: an exchange that carries no
   credential (an anonymous registry token) needs its origin trusted too, and one to a host the client cannot know
   when it is built goes through a client of the flow's own (3.4).
3. **The call's timeouts and `User-Agent`.** The call's `timeout` extension unless it sets one, every phase cut to what
   the call's deadline leaves, and the call's `User-Agent`, the client's, unless it sets one
   (`src/headgate/_auth.py:323-331`).
4. **Its failures are its own.** A network failure sending it or reading its answer, and an `httpx2.HTTPStatusError`
   the flow raises from its answer (`raise_for_status()`), become the `ClientError` a mint's would (`mint_error`,
   `src/headgate/_failures.py:459-507`): `TransportError` or `ClientTimeoutError`; `AuthError` for a 401 or 403 and
   `UpstreamStatusError` for another status, retryable as the token endpoint's `x-should-retry` or the default
   statuses say, and as the call stands. Each is named for the auth class and the exchange's request,
   `[RegistryAuth] GET https://auth.registry.example/token (exchange): ...`, where a mint's reads `(token mint)`:
   `mint_hop_failure` and `failed_on_auth_hop` (`src/headgate/_auth.py:220-246`, read at
   `src/headgate/_client.py:1309` and `:1572`) learn the `HTTPStatusError` whose request is an exchange. Its answer
   arrives read, up to 1 MiB, so `.json()` needs no `aread()`, and a larger one fails as `ResponseTooLargeError`
   naming it. Which breaker a failure is charged to is 4.8's rule.
5. **Its sends are its own.** It leaves the call's context behind, as a mint's hop built with the call's extensions
   does (`src/headgate/_auth.py:321`), and the retry layer gives it one of its own
   (`src/headgate/_core/_context.py:176-189`, `src/headgate/retry/_transport.py:622`): none of its sends is the call's,
   so the call's `retryable`, `sent` and attempts stay as they were. It travels the client's stack as a mint's hop
   does: its rate budget, the client's retry policy (never the call's `retry=`), and its middleware. A middleware sees
   each of its attempts as a call of its own: `call_view(request).call` is the exchange's `CallInfo` (its method and
   URL, no template), not the call's, `attempt` counts the exchange's sends, and `remaining` is `None`. No observer
   sees an event for it, and it counts toward `max_redirects`.
6. **Its answer is never the call's.** httpx2 returns the last answer a flow got as the call's. A flow that ends on an
   exchange whose answer is an error (`if token.status_code != 200: return`) raises what `raise_for_status()` on that
   answer would, mapped as in 4; one that ends on an exchange's success raises `TypeError` naming the flow, saying to
   yield the call's request after it.
7. **Kept out of cassettes.** While an exchange is in flight the client marks the context as a mint does
   (`MINT_IN_FLIGHT`, `src/headgate/_auth.py:116-119`), and a `CassetteFilter` refuses it whether or not it is built
   with `replaying=True`: its hooks raise `AssertionError` before vcrpy sends it on
   (`src/headgate/testing/_recording.py:131-134`), and so does the filter given as middleware, by the exchange's mark
   (`:159-160`), naming the recipe. Neither its request nor its answer reaches a cassette, and no replay sends it to
   the network. `replaying=` keeps its meaning for a mint's hop (2.8). The recipe, since a cassette holds the API's
   calls:

   ```python
   # Record with a token obtained beforehand, replay with any: the filter takes Authorization out of the cassette,
   # and vcrpy matches requests without it. An exchange, or a mint when replaying, fails the test.
   auth = BearerAuth(os.environ.get("REGISTRY_TOKEN", "test-token"))
   CASSETTES = CassetteFilter(auths=(auth,), replaying=True)
   ```

   The flow's exchange itself is tested against a `FakeTransport`, which records nothing. An SDK whose auth exchanges
   takes an `auth=` for its tests; a `CachedTokenAuth` is replayed seeded, as before.
8. **A mint's hops are exchanges.** `CachedTokenAuth` marks each request its mint yields (`_prepare_hop`, called at
   `src/headgate/_auth.py:1704`), so a mint writes no marker, and `exchange()` refuses one (section 1): one spelling.
   Its hops get 1 and 3 to 7, 7 as today: a recording leaves a mint's hop out, and a filter built with
   `replaying=True` refuses it. In 2's place they keep the trust they have today: the origin the mint addressed is
   trusted for the hop (`CHAIN_ORIGIN`, `src/headgate/security/_credentials.py:172-178`), and a redirect is followed
   within that origin and the trusted ones. Only a hop `CachedTokenAuth` prepared gets that trust; a request that sets
   `headgate.chain_origin` itself gets none. The premise is that a mint takes its token host from configuration, never
   from `request.url`: a mint is handed the call's request and nothing of its answers (`src/headgate/_auth.py:1700`),
   but a call's URL may be a server's (a next page on another origin), and a mint that builds its token URL from it
   hands that server the secret (open question 1). A flow's exchange is often addressed from the call's answer, which
   the API's server chose, and the client trusts that server with the call, not with what the flow exchanges. The mint
   keeps what is its own: what a vendor SDK sends from inside it is left out of a recording too, what its code raises
   is the token endpoint's failure (`_mint_step`, `src/headgate/_auth.py:1651-1667`), and that failure is shared with
   the calls waiting on it.

### 3. The call's requests, and the flow's own code

1. **Which a request is.** A request a flow yields is the call's when it carries the call's context: the request the
   flow was handed, one built with `extensions=request.extensions`, or a redirect's hop httpx2 built from one
   (`response.request`). It is an exchange when it is marked, and the call's own request marked is refused. A request
   built with the call's extensions is the call's unless it is marked, an exchange so built included: it is sent,
   counted and recorded as the call's, so a flow marks it. Anything else raises `TypeError` in `_CallerMarking`
   before it is sent:

   > `RegistryAuth.async_auth_flow yielded a request that is neither the call's nor an exchange: mark a request of
   > the flow's own with self.exchange(request); a rebuild of the call's own request is built with
   > extensions=request.extensions, or changes the call's request in place`

   The call's request with its extensions replaced or cleared gets the middleware's other wording ("add to
   `request.extensions` rather than replacing or clearing it"). The flow is named as `_flow_name` names it
   (`src/headgate/cache/_credentials.py:256-259`). It is the middleware's rule: the call's context is the call's word
   for a request, and the mark the flow's. Rejected: taking an unmarked request for the call's and giving it the
   call's extensions, which fixes a rebuild and leaves every unmarked exchange as leaky as today, without a word; and
   taking it for an exchange (the first heuristic).
2. **A body the flow wrote goes only to a trusted origin.** A request of the call's whose body the flow wrote (bytes
   in memory that differ from the call's body as the flow was handed it, or a stream other than the call's) is marked
   as an `attach`'s is (`_stamp`, `src/headgate/_auth.py:738-740`), `BODY_STAMPED` naming `Class.async_auth_flow`. The
   guard then sends it only to `base_url`'s origin and trusted ones, and refuses a hop elsewhere that would carry it
   before it is sent (`src/headgate/security/_credentials.py:200-208`), with a message that leads with
   `self.exchange(request)` for a request of the flow's own. A rebuild that keeps the body's bytes is not marked; a
   body an `attach` stamped keeps its stamp; a 303's GET carries no body. A cassette records the call's requests as
   they are sent, a body the flow wrote included, as it records one an `attach` wrote.
3. **The flow's own code is the flow's.** For a flow headgate does not ship, `_CallerMarking` marks the context as a
   mint does (`MINT_IN_FLIGHT` and `MINTING`, `src/headgate/_auth.py:116-127`) while the flow's own code runs, as it
   does while an exchange is in flight, never while a request of the call's is: what a vendor library sends from
   inside the flow is left out of a recording, as a mint's vendor request is, and the call's deadline passing then is
   charged to no breaker. What the flow's code raises is carried past the client's network-failure mapping, as a
   `stream()` block's is (`_BlockError`, `src/headgate/_client.py:261-267`), so no breaker and no `retryable` verdict
   sees an `OSError` or an `httpx2.HTTPError` the flow raised itself: it is raised as it is. An
   `httpx2.HTTPStatusError` is the failure of the request it names: an exchange's (2.4), or the call's own answer,
   which the call then goes on with as if the flow had ended on it, so the call's `expect=` reads its status. One that
   names any other request is raised as it is, as is anything else.
4. **What changes for code that runs today, and what to write:**
   - A token exchange or login of the flow's own: `yield self.exchange(...)`, its host trusted unless it is
     `base_url`'s, or the exchange as a `CachedTokenAuth`'s `mint`, whose hops need neither. One built with the
     call's extensions is the call's: mark it.
   - A request built in the call's place without its extensions (0.14.0's guide allowed it; 0.15.0's says to keep
     them), or a copy of `response.request` without its: `extensions=request.extensions`, or the request changed in
     place. The call's request with its extensions replaced or cleared: add to them.
   - A rebuild that writes a credential into the call's body (a JSON-RPC `auth` field) is refused at a hop to an
     untrusted origin, a 307's or a next page's: trust that origin if the credential is meant for it.
   - A flow that gives up on a failed exchange (`if token.status_code != 200: return`): it raises the exchange's
     error, where the token host's answer was the call's; catch that error.
   - A flow that ends on a request of its own after the call (a revoke): send that request outside the flow, through
     a client of its own, as a middleware's is (`src/headgate/_middleware.py:60-65`).
   - An exchange to a host unknown when the client is built (an anonymous registry's realm, a metadata token service
     the SSRF guard refuses under `block_private_hosts`): send it through a client of the flow's own, whose requests
     3.3 marks.
   - A third-party flow that yields a request of its own: a flow of yours drives it and marks each such request.
   - Code that catches `TransportError` for an `OSError` its flow raised: catch the `OSError`.
   - A cassette recorded with an exchange or a vendor's request in it holds its secret: re-record it under 2.7's
     recipe, and rotate the secret.

### 4. Interactions

1. **The redirect rule** (`src/headgate/cache/_credentials.py:133-139`, `:173-178`). After a redirect that changed the
   call's method answered it, a later yield of the call's own request (carrying its extensions, with its method and
   URL) is sent as a copy of the last request of the call's the server answered. An exchange is never so replaced, and
   never counts as an answer of the call's, as a mint's hop today (`hop`, `:169`, becomes every exchange). "Whatever
   else the flow yields goes as it is" now means an exchange, or a request carrying the call's extensions with another
   method or URL (the refused GET, `response.request`, re-authenticated); anything else is refused before the rule.
2. **`SigningAuth` and `CachedTokenAuth`**, whose flows are final. A `SigningAuth`'s yields only the call's request
   (`src/headgate/_auth.py:1078-1098`). A `CachedTokenAuth`'s yields the call's request, a copy built with its
   extensions (`settled`, `src/headgate/_auth.py:653-659`), whose body `attach` may stamp, and its mint's hops, which
   the base marks (2.8). Neither can yield an unmarked request, and neither changes; nor do the static auths, or
   httpx2's `DigestAuth`, which yield the call's own request. Each keeps the marks its own flow sets (3.3 marks only a
   flow headgate does not ship).
3. **The guard's declarations.** 0.13.3 held a flow's own request to the auth's declarations
   (`src/headgate/cache/_credentials.py:217-236`), so that a name the guard did not know could not follow it to an
   origin the client does not trust. An exchange reaches no such origin, so it is held to none, as a mint's hop is held
   to none (`:169-171`): its `X-Client-Secret` and its `?client_id=` need no declaration. The call's requests stay held
   to them.
4. **Redaction.** Every URL headgate shows, in an error's message, an event or httpx2's log line, has its userinfo
   redacted, and the values of the well-known secret parameters (`client_secret`, `password`, `assertion`,
   `subject_token`, ..., `src/headgate/_url.py:68-118`) and of every parameter an auth or middleware declares; an
   exchange's URL is one of them. An exchange needs no declaration, so a query credential it sends under a name
   redaction does not know is declared in `credential_params` to be redacted. A cassette redacts nothing of an
   exchange: it never holds one.
5. **The cache.** An exchange, a mint's hop included, is sent past the cache: never looked up, never stored. A hop is
   never stored today, since the cache writes only what a call's reader accepted (`src/headgate/_client.py:862`,
   `:912`), but a GET hop is looked up (`src/headgate/cache/_transport.py:755-764`), so an entry a call stored for its
   URL would answer it. A rebuild of the call carries the call's extensions, so the cache keeps each view's and call's
   headers apart.
6. **The retry layer.** An exchange is retried on a context of its own under the client's policy, never the call's
   `retry=`: a POST exchange is sent again after a 429, a 503 or a dropped connection only with an idempotency key, or
   when nothing of it was written, as any POST. A retry of the call's request never repeats an exchange: the flow runs
   above the retry layer, once per call.
7. **Pagination.** Each page of a walk is a call, so a flow that exchanges on every call exchanges on every page (a
   `CachedTokenAuth` mints once for the walk). A next page the server names on another origin is a call there: the
   guard withholds the call's credentials, as today; an exchange the flow addresses from that page's URL (a JSON-RPC
   login to `request.url`) is refused (2.2), and a body the flow wrote on the page's request is refused there (3.2), so
   a cursor cannot draw the password to its host; the walk raises it as that page's error. A walk's cassette holds its
   pages, never its exchanges.
8. **The breaker.** An exchange's failure, a mint's hop's included, is charged as a send of the call's would be when
   the exchange went to the call's own origin: a network failure once it reached the network, a 5xx raised as its
   error (2.4, 2.6). One to any other origin is charged to none. On `main` the rule is by order: a failure is charged
   only once the call's own send was dispatched (`src/headgate/_client.py:1314`, `:1560`), and `failed_on_auth_hop`
   exempts a mint's hop wherever it went. So an exchange that fails after the call's first send (a 401's realm) is
   charged to the API origin whichever host failed, one that fails before it (a mint, or an exchange first) is charged
   to none, and an API whose own token endpoint is down never opens its breaker. The call's deadline passing while an
   exchange is in flight, or while the flow's own code runs, is charged to none (`MINTING`, read at
   `src/headgate/_client.py:1591`), as during a mint today, and what the flow's code raises is charged to none (3.3).

### 5. Compatibility

**The release is 0.17.0**: it adds a public method and refuses code that ran, which before 1.0 is a minor release.

- **Added**: `Auth.exchange(request)`, its refusals (section 1), and what an exchange gets (section 2), its timeouts,
  `User-Agent` and failures of its own among it.
- **Security**, one entry: a flow's own request was sent as any request, so a 307 or 308 re-sent its body to the
  origin the redirect named, a server-named realm received its body, headers it copied from the call reached an
  untrusted origin, a body the flow wrote on the call's request followed a redirect or a next page anywhere, and a
  cassette recorded the exchange's secret and token, and what a vendor library sent from inside the flow. A flow marks
  its own requests now: an exchange goes only to trusted origins and never reaches a cassette, a body the flow writes
  goes only to trusted origins, and what its own code sends is left out of a recording. A request built with the
  call's extensions is the call's: an exchange so built is marked. A cassette recorded before holds these: re-record
  it, and rotate the secrets it holds.
- **Changed**, one entry each:
  1. 3.1: a request that is neither the call's nor marked is refused, with what that fixed (one cache entry for two
     tenants, a taken POST `retryable`) and what to write, and a request built with the call's extensions is the
     call's, an exchange so built included;
  2. 3.2: a body the flow writes on a request of the call's goes only to trusted origins;
  3. 2.2: an exchange to an origin the client does not trust raises `ClientConfigurationError`, whatever it carries,
     and its names need no declaration, which ends 0.13.3's rule for a flow's own request;
  4. 2.1 and 2.8: an exchange's redirect off the trusted origins is refused and one between them followed, a mint's
     hop's to a trusted origin included, which was refused;
  5. 2.6: a flow that ends on an exchange raises its error, or `TypeError` after a success;
  6. 3.3: what a flow's own code raises is raised as it is, an `HTTPStatusError` as the failure of the request it
     names; and what it sends through a client of its own is left out of a recording, as a mint's vendor request is,
     so a replay without `replaying=True` sends it on to the network, where it was replayed from the cassette;
  7. 4.8: an exchange's failure is charged by its origin, not by when it happened;
  8. 2.4: an exchange's answer is handed over read, capped at 1 MiB;
  9. 2.7: a `CassetteFilter` refuses an exchange when recording too, where it recorded it as sent.
- **Fixed**: a `CachedTokenAuth` mint's GET hop was looked up in the client's cache; it, and every exchange, is sent
  past it (4.5).

The auth guide's exchange section becomes a subsection of "Your own auth", **Requests of the flow's own**, replacing
`docs/auth.md:82-91`: section 3.1's rule in two sentences, the registry flow above, section 2 as a list of what an
exchange gets, 3.2 and 3.3 in a paragraph each, and the pointer to `CachedTokenAuth` for a flow that exchanges a
long-lived credential for a token. In the same section, `docs/auth.md:45-55` holds the call's requests to the
declarations and says an exchange needs none, and `docs/auth.md:93-103` lists what else a flow yields as an exchange,
or the refused GET re-authenticated or copied with its extensions. The other pages follow:

- `docs/auth.md`'s `CachedTokenAuth` section: a mint's hops are exchanges whose origin is trusted, a mint takes its
  token host from configuration, and `:266` and `:291` say "the mint" where they say "the exchange";
- `docs/security.md:73-77`: 2.1, 2.2, 2.8 and 3.2;
- `docs/testing.md:366-383`: 2.7 and its recipe, and 3.3's vendor request, dropping "is recorded as it is sent";
- `docs/observability.md:110-112`: every exchange carries the client's `User-Agent` unless it sets one;
- `docs/breaker.md:37`: an exchange's failure to another origin than the call's records nothing, and one to the call's
  own origin counts as the call's send would; beside it, what an auth flow's own code raises records nothing.
  `docs/breaker.md:49`: nor does a deadline passing while the flow's code runs or an exchange is in flight;
- `docs/errors.md:44` and `README.md:418`: `ForbiddenDestinationError` is a hop the SSRF guard refused, an exchange
  redirected off the trusted origins, or a body a hook or flow wrote sent off them, and the `ClientConfigurationError`
  line beside each names an exchange to an origin not trusted; `docs/errors.md:68`: no exchange's request counts
  toward `sent`; `docs/errors.md:126`: a failed exchange, a mint included, is reported against its own request;
- `docs/retries.md:71`, `docs/deadlines.md:30`, `docs/rate-budgets.md:44` and `:78`, and
  `docs/configuration.md:300-304`: "an exchange, a mint's hop included" where they say "a token mint's hop", and
  configuration.md says what a middleware sees (2.5);
- `docs/design.md:34` and `:87`: "call" where they say "exchange", so the word names one thing.

The docstrings follow: `Auth` (`src/headgate/_auth.py:335-359`); `CachedTokenAuth`'s and `mint`'s (`:1347-1353`,
`:1496`), and the messages and comments that say "exchange" for the mint (`:310`, `:514`, `:1330`, `:1549`, `:1569`),
which say "mint"; `MINTING`'s (`:126`), which says "the client" for the call's send; `ClientConfigurationError` and
`ForbiddenDestinationError` (`src/headgate/_errors.py:366-372`, `:416-426`), the first saying "the mint" for "the
exchange"; `_CallerMarking` (`src/headgate/cache/_credentials.py:119-140`); the guard's module
(`src/headgate/security/_credentials.py:33-38`); and `CassetteFilter`'s (`src/headgate/testing/_recording.py:9-12`).
The private `Client._exchange` keeps its name.

### 6. Test plan

Each test fails on `main`. In a new `tests/auth/test_exchanges.py`:

1. `test_exchange_marks_and_returns_the_request`, and `test_exchange_refuses_what_is_no_absolute_request` (a `str`,
   `TypeError`; `"/token"`, `ValueError`; each naming the flow).
2. `test_exchange_names_its_own_host`: a copied `Host` becomes the URL's; a copied `Content-Length` or
   `Transfer-Encoding` raises `TypeError`.
3. `test_exchange_is_refused_while_a_mint_runs`, and `test_an_override_of_exchange_that_does_not_mark_is_refused`.
4. `test_an_exchange_is_held_to_the_trusted_origins`: a 307 or 308 to an untrusted origin and to another port is
   refused, nothing sent there; one between trusted origins, and one within its origin, is followed; a mint's hop
   redirected to `base_url`'s origin is followed.
5. `test_an_exchange_goes_only_to_a_trusted_origin`: a realm on an untrusted origin, carrying a body, a header
   credential, the call's copied headers or nothing, raises `ClientConfigurationError` before it is sent; on a trusted
   origin and on `base_url`'s it goes as written.
6. `test_an_exchanges_own_names_need_no_declaration`: `X-Client-Secret` and `?client_id=` on a trusted origin.
7. `test_an_exchange_takes_the_calls_timeouts_and_user_agent`: each cut to the deadline; its own `timeout` and
   `User-Agent` win.
8. `test_an_exchanges_answer_arrives_read_and_capped`: `.json()` without `aread()`; past 1 MiB,
   `ResponseTooLargeError` naming the auth and `(exchange)`.
9. `test_an_exchanges_failure_is_its_own`: a refused connection, and `raise_for_status()` on a 401 (`AuthError`, not
   retryable) and on a 503 with `Retry-After` (retryable, its `retry_after`), each named for the auth and its request.
10. `test_an_exchange_is_charged_by_its_origin`: to the call's own origin, refused connections open its breaker, a
    mint's hop's included; to another, none is charged, before the call's first send or after it; a deadline during
    an exchange is charged to none.
11. `test_an_exchanges_sends_are_not_the_calls`: a POST call whose exchange writes and drops leaves `retryable` and
    `sent` as the call stands; the client's policy re-sends the exchange under the call's `retry=None`; one built with
    the call's extensions and marked leaves the call's context behind.
12. `test_a_middleware_sees_an_exchange_as_a_call_of_its_own`: `call_view()` names the exchange, counts its own
    attempts and has `remaining=None`; an observer sees no event for it.
13. `test_a_flow_that_gives_up_raises_the_exchanges_error` (a 503, `UpstreamStatusError` named for the exchange, the
    API origin's breaker untouched), and `test_a_flow_that_ends_on_an_exchanges_success_is_refused` (`TypeError`).
14. `test_an_unmarked_request_of_the_flows_own_is_refused`: before it is sent, the message leading with
    `self.exchange(request)`; `test_a_rebuild_without_the_calls_extensions_is_refused`, parametrized over a request
    built without them, the call's with them replaced, cleared, and a copy of `response.request` without its; and
    `test_marking_the_calls_request_is_refused`.
15. `test_a_body_the_flow_wrote_goes_only_to_a_trusted_origin`: a Zabbix-style call whose body the flow rewrote with
    the session, answered 307 to another origin, is refused before it is sent; so is an unmarked login built with the
    call's extensions on a next page on another origin; each message leads with `self.exchange(request)`.
16. `test_a_rebuild_with_the_calls_extensions_is_the_call`: one that keeps the body's bytes is not stamped (its 307 to
    a CDN is followed, and the call recorded); one that rewrote the body is stamped `Class.async_auth_flow`.
17. `test_what_a_flows_own_code_raises_is_its_own`: an `OSError` and an `httpx2.ConnectError` raised as they are, the
    breaker untouched; `raise_for_status()` on the call's 401 read by the call's `expect=` (`AuthError`), and on an
    exchange's, 2.4's error.
18. `test_an_exchange_is_never_sent_in_the_calls_place`: POST, 303, GET, 401, an exchange, the call; the GET goes in
    the call's place, the exchange as written.
19. `test_an_exchange_is_sent_past_the_cache`, a mint's GET hop too: an entry a call stored for its URL answers
    neither.
20. `test_a_walks_page_on_another_origin_takes_no_exchange_there`: the login is refused, the password never sent.

In `tests/testing/test_cassettes.py`:

21. `test_an_exchange_fails_a_recording_and_a_replay`: with `replaying=False` and `True`, through the configuration
    and as middleware, an `AssertionError` naming the recipe before vcrpy sends the exchange on, nothing reaching the
    network and nothing of it in the cassette, over a gzip, a header, a text, an XML and a nested-JSON answer and a
    JSON-RPC login.
22. `test_a_flows_own_code_is_left_out_of_the_cassette`: a vendor's own httpx2 client called inside a flow; its request
    is left out of a recording, a filter with `replaying=True` refuses it, and the call's request after it is recorded.
23. `test_the_mark_ends_with_the_exchange`: a recorder hook of the test's own sees an exchange marked and the call's
    request after it unmarked, so the call is recorded.
24. `test_a_replay_under_an_auth_that_sends_no_exchange`: 2.7's recipe.

Rewritten, since they pin today's rule: in `tests/security/test_credential_origins.py`,
`test_an_auths_own_request_carries_its_credentials_only_to_a_trusted_origin`,
`test_a_flows_rebuild_of_the_calls_request_is_sent_as_any_request`, and the base-origin case of
`test_a_mint_hops_redirect_off_its_origin_is_refused`; in `tests/testing/test_cassettes.py`,
`test_an_auths_own_exchange_is_recorded_as_sent_and_replays` and
`test_a_flows_rebuild_of_the_calls_request_is_recorded_as_the_call`; in `tests/auth/test_resend_bodies.py`,
`test_a_flow_still_sends_what_it_yields_after_a_redirected_calls_success`; and the own-request cases of
`tests/security/test_own_auth_declarations.py`. Every other test whose flow yields a request of its own marks it, or
builds it with the call's extensions.

### 7. Decisions, and open questions

1. **The marker is `Auth.exchange(request)`**, not final: the yield refuses an override that does not mark (section 1).
2. **An exchange carrying no credential is refused at an untrusted origin too** (2.2). Sending a bare one (no body, no
   header but those never a credential, no secret-named parameter) is a second rule, and lets a key under a name
   redaction does not know (`?k=`) through.
3. **That refusal is `ClientConfigurationError`** (2.2): the client's own `trusted_origins` lacks the host. A redirect
   off the trusted origins and a stamped body sent off them stay `ForbiddenDestinationError`, whose destination came
   from data.
4. **A redirect between trusted origins is followed** (2.1), a mint's hop's included.
5. **A mint's hops keep the trust of the origin their mint addressed** (2.8), given only to the hops `CachedTokenAuth`
   prepared. Every exchange only to `base_url`'s origin and `trusted_origins` would break every mint to a separate
   token host, and trust that host with the call's own credentials too.
6. **`exchange()` refuses while a mint runs**: a mint's hops are exchanges already, and one spelling stays one.
7. **A request built with the call's extensions is the call's unless marked**; a marked one leaves the call's context
   behind, as a mint's hop does (`src/headgate/_auth.py:321`).
8. **An exchange's answer arrives read, capped at 1 MiB** (2.4), as a mint's: a flow's own `aread()` is unbounded, and
   a read that failed there would fail unnamed.
9. **What the flow's own code sends is left out of a recording as a mint's is; an exchange is refused in either
   mode** (2.7, 3.3). A mint's vendor request already behaves so, and an exchange, which no replay can serve, is a
   mistake under a cassette whenever it runs.
10. **The release is 0.17.0** (section 5), not 0.16.1: 0.13.3 refused code that ran in a patch release, but this adds
    a public method.

Open, each with a recommendation:

1. **Should a `CachedTokenAuth` mint for a call to an origin the client does not trust?** The guard strips the token
   there anyway, and a mint that builds its token URL from `request.url` then hands a server-chosen origin its secret.
   Recommended: no, in a change of its own: skip the mint and `attach` for such a call. It costs nothing (the token
   never reached that origin, nor a redirect from it), and it makes the premise in 2.8 a rule rather than advice.
2. **Should a body a middleware writes be stamped, as a hook's and a flow's are?** Recommended: no. A middleware's body
   write is usually no credential (compression, an envelope), and stamping it would refuse a gzip middleware's 307 to
   a CDN; a credential in a body belongs in `sign`, `attach` or a flow, whose writes are stamped. The middleware guide
   says so.

## Left to the builder

- Internal names: whether `AUTH_HOP`, `_MINTED_BY`, `MINT_IN_FLIGHT`, `MINTING`, `mint_hop_failure` and
  `failed_on_auth_hop` are renamed for what they now cover. The in-flight mark tells a mint, a flow's own code and an
  exchange apart, which the filter (2.7) and `exchange()` (section 1) read. `ContextVar.reset` restores the value its
  token replaced, so `_CallerMarking` sets each mark in a block that spans no other layer's, marks only a flow headgate
  does not ship (a `CachedTokenAuth`'s mint marks itself), and leaves a call's own send as the call found it, so a
  client called from inside another's mint stays marked.
- Making the chain origin's trust (2.8) a mark no user code can write, such as a private object; charging an exchange's
  failure (4.8) by the failing request's own origin and progress, not the call's; carrying what the flow raises past
  the mapping, and taking an answer the flow raised on as the call's, from wherever the flow raised.
- A mint's hop stays prepared and read by the mint (`src/headgate/_auth.py:1704-1705`) and passes `_CallerMarking` as
  it does today.
- The wording of every message, which names the flow, what it did and what to write, and test layout, as long as each
  behavior above has a test that fails without the change.
