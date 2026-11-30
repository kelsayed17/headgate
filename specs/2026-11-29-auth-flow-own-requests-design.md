# An auth flow's own requests

Status: accepted · 2026-11-29, revised after review, after the review of the combined 0.17.0 batch, and after its
re-check (the two revisions below, which the sections that follow now read as; the later one wins where they differ).
For 0.17.0. The goals and anti-goals of
`specs/2026-11-05-public-api-redesign-design.md` and `specs/2026-11-27-api-second-pass-design.md` bind it.

## Revision after the re-check

The re-check of the revision below found two blockers and four small gaps. These decisions supersede it where they
conflict, and the sections below are edited to match:

1. **Declared origins** (1, 2.2, 4.7). Trust at any origin a flow's own request is addressed to gave a server-named
   origin the flow's credential, which 0.16.0 withheld: the guide's registry sent its `Basic` credential to a realm a
   redirect target's 401 named on `cdn.evil.example`, and a login addressed from a walk's next page went to that page's
   origin. `Auth` gains `own_request_origins`: the origins the auth's own requests may go to besides `base_url`'s and
   the trusted ones, a `frozenset` of origins as `SecurityOptions(trusted_origins=)` takes them, as a class attribute
   or a property like `credential_headers`, `frozenset()` by default and not abstract. It is read and checked once
   where the client is built (`_stack.py`, with `trusted_origins`' own check), and a bad one raises there, naming the
   auth's attribute. A request a flow marks (`Sender.OWN`) addressed to an origin neither trusted nor declared is
   refused before anything is sent, as `ForbiddenDestinationError` named for the auth and the request, its query
   redacted, saying a server may have named the origin and that it goes in `own_request_origins` if the request is
   meant for it. The guard refuses it, in `_hold`, where it holds an own request's redirects: it is the one place that
   knows the trusted origins and sees every hop, a wrapped flow's and a retry's included, before anything is sent.
   (The driver at the yield was the other place; it would need the trusted origins passed in, and would see an own
   request only as the flow yields it.) At a declared origin the revision below holds. A `CachedTokenAuth` mint's hops
   keep 0.16.0's rule, trusted at the origin their mint addresses with no declaration, a wrapped one's included: a
   mint addresses its token endpoint from its own configuration, while a flow's own request often answers a server's
   challenge.
2. **A mint's hop withholds only the call's credentials it copied** (2.2, 2.8). `COPIED_HEADERS` of a mint's hop
   counts only the call's credentials: `Authorization`, `Proxy-Authorization`, `Cookie` and the names the auth
   declares. The full by-value rule withheld a mint's own `X-Client-Id`, equal to the client-wide one, from a token
   endpoint that needs it, which 0.16.0 sent; the old bearer a re-mint copies stays withheld. A flow's own request
   keeps the full by-value rule.
3. **The recipe** (2.7). The guide's pytest-recording recipe builds the filter with `replaying=True` whenever vcrpy
   replays: under `--record-mode=none`, and under `once` over an existing cassette, whose path pytest-recording's
   `vcr_cassette_dir` and `default_cassette_name` give, so the recipe computes it per test.
4. **`HttpOptions.headers`** keeps the `|` (on either side) and `copy()` its `mappingproxy` had, each a new `dict`.
5. **A copied `Cookie`** (2.2) is refused at any origin but the call's own, trusted or not: the jar would never send
   the API's session to a partner the client trusts.
6. **Following a redirect** (2.1). Under `follow_redirects=True`, the default, httpx2 follows a redirect before the
   flow sees it; a flow follows its own request's redirect itself only on a call made with `follow_redirects=False`,
   as the refusal and the guide now say.

## Revision after the 0.17.0 review

An adversarial review of the batch found two security problems and three regressions. These decisions supersede the
first design where they conflict, and the sections below are edited to match:

1. **Trust, per request** (2.2). A request of the flow's own is trusted as a mint's hop is: at the origin it is
   addressed to, for itself alone. It carries there exactly what the flow put on it, and nothing anyone else stamps: a
   middleware's credentials, and what it copied of the call's headers (the client's, the view's, the call's own), are
   withheld there unless that origin is trusted. The first design's refusal of an own request to an untrusted origin, as
   `ClientConfigurationError`, is gone: requiring the token host in `trusted_origins` made that trust global, so the
   token host got the middleware's API key, and a next page the API named there got the call's bearer (in 0.16.0 an
   untrusted token host received the body alone). One that carries a credential of the call's (a name the auth declares,
   or `Authorization`, `Proxy-Authorization` or `Cookie`, with the call's value, as `headers=request.headers` copies it)
   is refused with `TypeError` where it is yielded, saying to build its headers fresh: a server-named realm gets only
   what the flow put on the request itself. An origin the client trusts with the call's credentials (`base_url`'s,
   `trusted_origins`) may have them, so one addressed there is sent: a refresh endpoint may want the call's token, and
   the call's request may go there anyway.
2. **Redirects** (2.1, 2.8). An own request's and a mint's hop's redirect off its own origin is refused, a trusted
   origin's included, as 0.16.0 refused a mint's: the first design's trusted-to-trusted rule re-posted a mint's
   `client_secret` to a trusted CDN. A flow that means to follow one yields the redirected request itself, marked.
3. **Redaction** (2.4, 4.4). An own request's and a mint's hop's URL is logged and put in errors with every query
   value redacted, since its parameters need no declaration and so are never registered: httpx2's log line, the
   error's message and `url`, and the relative-URL `ValueError`.
4. **The cassette recipe** (2.7). The guide's pytest-recording recipe builds the filter with `replaying=True` when
   `record_mode` is `"none"`, so a vendor library's request inside a flow is refused rather than sent live on replay.
5. **A flow that drives a `CachedTokenAuth`** (4.2). A request a `CachedTokenAuth` marked as its mint's hop is a hop,
   whichever flow yields it, as in 0.16.0: the first design refused every mint of a wrapper that adds a header.
6. **The call's network failures inside the flow** (3.3). An httpx2 error that names a request the flow sent (the
   call's, or one of its own) is that request's failure, mapped as before and judged by the call: a body that drops
   while the flow reads the call's answer, or a malformed digest challenge's `ProtocolError`. Only what is no httpx2
   error on a request it sent (an `OSError` of the flow's own code, a vendor library's error) is the flow's own.
7. **A body the flow only read** (3.2). The caller's streamed upload a flow reads (`await request.aread()`, or
   `requires_request_body = True`) and does not change is not stamped: a body is judged by its bytes, once read,
   against what the call's stream gave.
8. **Naming** (2.4). A redirect refusal is named for the auth and the redirected request, as the request's other
   failures are (`[RegistryAuth] POST https://cdn.example/token (own request): ...`), not for the call.
9. **The name** (1). `Auth.exchange` is `Auth.own_request`: `exchange` is a common attribute in trading-venue auths,
   and ty rejects `self.exchange = "binance"` over the method. "Exchange" stays where it means a token exchange.

## Why

An `Auth`'s `async_auth_flow` may send requests of its own besides the call's: a token exchange, a JSON-RPC login to
the call's own URL, a registry's token request to the realm a 401's `WWW-Authenticate` names, a vendor library's
request from inside the flow. On `main` (0.16.0's code) a request the flow yields is sent as any request
(`docs/auth.md:82-91`), as in 0.14.0, without the preparation a `CachedTokenAuth` mint's hop gets (`_prepare_hop`,
`src/headgate/_auth.py:293-332`), and what the flow's own code sends or raises is taken for the call's. Each row was
reproduced on `main`; the test in section 6 that pins it fails there:

| On `main` | Pinned by |
| --- | --- |
| A 307 from the token host re-sends its form body, a client secret, to the origin it names, trusted or not (the extender's x02) | `test_an_own_requests_redirect_off_its_own_origin_is_refused` |
| A host a server names (a 401's `Bearer realm`) receives, from a request of the flow's own built with `headers=request.headers`, the call's own credential, the call's and its view's headers, and the call's `Host` | `test_an_own_request_is_trusted_at_its_own_origin_for_itself`, `test_an_own_request_carrying_a_credential_of_the_calls_is_refused` |
| Its query, a key under a name no secret-name list holds, shows in clear in httpx2's log line and its errors, as a mint's hop's does | `test_an_own_requests_url_is_shown_with_every_query_value_redacted` |
| A body the flow wrote on the call's request (Zabbix's `auth` field; a login built with `extensions=request.extensions`) follows a 307 or a next page to any origin | `test_a_body_the_flow_wrote_goes_only_to_a_trusted_origin` |
| A cassette records the own request, its secret and the token, whatever form the answer takes, and what a vendor library sends from inside the flow | `test_an_own_request_fails_a_recording_and_a_replay`, `test_a_flows_own_code_is_left_out_of_the_cassette` |
| An own request goes out with no `timeout` and no `User-Agent` | `test_an_own_request_takes_the_calls_timeouts_and_user_agent` |
| Its failure is the call's: a refused connection is `[api.example] GET x: refused`, and a flow's `raise_for_status()` on the token host's 401 a `TransportError` with `retryable=True` | `test_an_own_requests_failure_is_its_own` |
| A flow that gives up on a failed own request hands the token host's answer back as the call's (`transient 503 for GET x`) | `test_a_flow_that_gives_up_raises_its_own_requests_error` |
| An `OSError` the flow's own code raises (a key file that is missing) is a `TransportError`, `retryable=True`, charged to the API origin's breaker | `test_what_a_flows_own_code_raises_is_its_own` |
| The breaker is charged by order, not by origin: once the call's own send went out (a 401's realm) an own request's failure is charged to the API origin, whichever host failed; before it, nothing is, so an API whose own token endpoint is down never opens its breaker | `test_an_own_request_is_charged_by_its_origin` |
| A rebuild of the call without its extensions loses the call's state: two tenants' views share one cache entry, and a POST the server took is `retryable` with `sent=False` | `test_a_rebuild_without_the_calls_extensions_is_refused` |

Three ways of telling a flow's own request from the call's failed review in 0.15.0's development. **By extensions
alone** (whatever lacks the call's extensions is an own request): a rebuild of the call without them, as 0.14.0's guide
allowed, became an own request, its redirect to a CDN refused and the call left out of the cassette. **By method and
URL**: a JSON-RPC login, a POST to the call's own URL, was taken for the call and recorded with its password.
**Recording own requests with their secrets redacted**: the token survived in a gzip body, a response header, plain
text, XML and nested JSON. `test_a_rebuild_with_the_calls_extensions_is_the_call` and
`test_an_own_request_fails_a_recording_and_a_replay` pin each lesson.

No rule reads a flow's intent off its request, so the flow says it: it marks its own requests; a request that is
neither the call's nor marked is refused, as a middleware's `call_next` refuses one without the call's extensions
(`src/headgate/_middleware.py:111-120`); and what the flow's own code does is the flow's.

## Goals

1. A request a flow sends of its own is marked, in one spelling, and gets what a mint's hop gets.
2. It carries only what the flow put on it, to the origin it is addressed to and no other; a credential the flow
   writes into the call's body reaches only an origin the client trusts, whichever server named the URL.
3. Every request a flow yields is the call's or an own request, and anything else fails before it is sent, naming the
   fix; what the flow's own code sends or raises is never taken for the call's.

## Non-goals

- A token cache for a flow of your own: that is `CachedTokenAuth`.
- Own requests from a `SigningAuth`: its flow is final, and `sign` is synchronous.
- Recording an own request in a cassette, redacted or not.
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

- **A method on `Auth`**, `token = yield self.own_request(httpx2.Request("POST", url, data=form))`. Found on `self.`
  and where the guide teaches a flow; typed `(httpx2.Request) -> httpx2.Request`, so the flow keeps httpx2's
  `AsyncGenerator[httpx2.Request, httpx2.Response]`; one member and no top-level name, which the static auths and
  `SigningAuth` carry unused. An override that does not mark is refused at the yield (section 3); an instance
  attribute of the same name shadows it and fails at the flow's first call (`'str' object is not callable`).
- **A module function**, `yield own_request(httpx2.Request(...))`: the same typing, found only through the docs and an
  import, as a 59th top-level name, callable outside any flow, and shadowed by a module's own of that name.
- **A request extension**, `extensions={"headgate.own_request": True}`: untyped (a misspelled key is an unmarked
  request), beside `timeout` in one dict, and it publishes the mark a mint's hop carries privately (`AUTH_HOP`,
  `src/headgate/_auth.py:111-114`).
- **A `Request` subclass**, `yield OwnRequest("POST", url, data=form)`: typed, and sent as it is by a bare httpx2
  client, but a public class that mirrors `httpx2.Request`'s constructor, a request a library built must be copied
  into, and httpx2 builds each redirect from it as a plain `httpx2.Request`, so its hops need the extension anyway.

A wrapper the flow yields (`yield OwnRequest(request)`, as a mint ends with `Minted`) reaches a bare httpx2 client as
an object it cannot send; it was not a candidate.

**Decision: the method, `Auth.own_request`**, named for what it marks. It was `Auth.exchange`, the guide's word ("a
token exchange"), until the 0.17.0 review: `exchange` is a common attribute in trading-venue auths (the guide's own
`SigningAuth` example is an `ExchangeAuth`), and ty rejects `self.exchange = "binance"` over the method:

```python
def own_request(self, request: httpx2.Request, /) -> httpx2.Request:
```

It marks *request* as one the flow sends of its own and returns it; under a bare `httpx2.AsyncClient` nothing reads
the mark, as a `SigningAuth` signs nothing there. It sets the request's `Host` to its URL's, so one copied from the
call's headers does not name the API's host to the token host. It raises `TypeError` for anything but an
`httpx2.Request` (a subclass is one), named by its type alone; for a `Content-Length` or a `Transfer-Encoding` that
does not frame its own body (one copied from the call's headers); and while a `CachedTokenAuth` mints, since a mint's
hops are its own requests already (2.8). It raises `ValueError` for a relative URL, which is sent as it is, not
joined onto `base_url`, naming it with every query value redacted (2.4). Each names the flow
(`RegistryAuth.async_auth_flow`), as a mint's step is refused (`src/headgate/_auth.py:308-320`). `exchange_request`
(longer) was the other name.

A registry's flow reads:

```python
@override
async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
    response = yield request
    if response.status_code != 401:
        return
    realm, params = _challenge(response.headers["WWW-Authenticate"])
    token = yield self.own_request(httpx2.Request("GET", realm, params=params, headers={"Authorization": self._basic}))
    token.raise_for_status()
    request.headers["Authorization"] = f"Bearer {token.json()['token']}"
    yield request
```

with no origin to trust: the realm is trusted for the request itself, which carries only the flow's `Basic` there
(2.2).

### 2. What an own request gets

The wrapper that drives every flow (`_CallerMarking`, installed at `src/headgate/_stack.py:172`, its loop at
`src/headgate/cache/_credentials.py:150-187`) prepares an own request with the function that prepares a mint's hop
(`_prepare_hop`) and reads its answer as a mint's is read (`_read_hop`, `src/headgate/_auth.py:269-290`). So:

1. **Held to its own origin.** A redirect within the origin it was addressed to is followed; one to any other origin,
   another port and a trusted origin included, is refused before it is sent, as `ForbiddenDestinationError`, as a
   mint's hop's redirect off its origin is (`src/headgate/security/_credentials.py:189-197`): httpx2 sends a body again
   on a 307 or a 308, and the trusted origins are trusted with the call's credentials, not with a client secret. The
   refusal is named for the auth and the redirected request, as its other failures are (4). Under
   `follow_redirects=True`, the default, httpx2 follows a redirect before the flow sees it, so a flow that means to
   follow one has the call made with `follow_redirects=False`, which hands it the 3xx, and yields the redirected
   request itself, marked, to an origin it may go to (2). (The first design followed a redirect between trusted
   origins; the review showed it re-posting a mint's `client_secret` to a trusted CDN.)
2. **Only to an origin it may go to, and trusted there for itself.** An own request goes to `base_url`'s origin, a
   trusted one, or one its auth declares in `own_request_origins`, which the client need not trust; one addressed to
   any other origin is refused before anything is sent, in the guard's `_hold`, as `ForbiddenDestinationError` named
   for the auth and the request: a server may have named that origin (a 401's realm, a redirect target's, a next
   page's URL), and the request carries the auth's credential (the re-check showed the registry's `Basic` credential
   going to a realm on `cdn.evil.example`). A mint's hop needs no declaration (8). The guard trusts it there for what
   the flow put on it,
   its headers, its query and its body, so none of its names needs a declaration (4.3), and for nothing anyone else
   stamped: a middleware's credentials are withheld there, as at any untrusted origin, and so is what it copied of the
   call's headers (the client's, the view's, the call's own), which `_prepare_hop` records as the names it carries
   with the call's values (`COPIED_HEADERS`), a header the flow set to the value the client sets everywhere
   included, since nothing tells the two apart; a trusted origin gets them all. One that carries a credential of the
   call's (a name the auth declares, or `Authorization`, `Proxy-Authorization` or `Cookie`, with the call's value, as
   `headers=request.headers` copies it) raises `TypeError` where it is yielded, naming the flow, the credential and the
   origin and saying to build its headers fresh, unless that origin is trusted with the call's credentials; the call's
   `Cookie` is refused at any origin but the call's own, a trusted one's included, since the jar scopes it to its
   domain. The
   first design refused an own request to an untrusted origin, as `ClientConfigurationError`, and so required the token
   host in `trusted_origins`; the review showed that trust to be global: the token host got the middleware's API key,
   and a next page the API named there got the call's bearer, where 0.16.0 sent an untrusted token host the body
   alone. The flow chooses where its own request goes, so it addresses it from configuration, or from a server it means
   it for (a registry's realm, named by the registry the call is for).
3. **The call's timeouts and `User-Agent`.** The call's `timeout` extension unless it sets one, every phase cut to what
   the call's deadline leaves, and the call's `User-Agent`, the client's, unless it sets one
   (`src/headgate/_auth.py:323-331`).
4. **Its failures are its own.** A network failure sending it or reading its answer, and an `httpx2.HTTPStatusError`
   the flow raises from its answer (`raise_for_status()`), become the `ClientError` a mint's would (`mint_error`,
   `src/headgate/_failures.py:459-507`): `TransportError` or `ClientTimeoutError`; `AuthError` for a 401 or 403 and
   `UpstreamStatusError` for another status, retryable as the token endpoint's `x-should-retry` or the default
   statuses say, and as the call stands. Each is named for the auth class and the request,
   `[RegistryAuth] GET https://auth.registry.example/token?service=*** (own request): ...`, where a mint's reads
   `(token mint)`: `mint_hop_failure` and `hop_request` (`src/headgate/_auth.py:220-246`, read at
   `src/headgate/_client.py:1309` and `:1572`) learn the `HTTPStatusError` whose request is an own request. Its
   parameters need no declaration, so none is registered as secret: its URL, and a mint's hop's, is shown with every
   query value redacted, in httpx2's log line (while the client marks it as in flight, 7), the error's message and
   `url`, and the relative-URL `ValueError`. Its answer arrives read, up to 1 MiB, so `.json()` needs no `aread()`, and
   a larger one fails as `ResponseTooLargeError` naming it. Which breaker a failure is charged to is 4.8's rule.
5. **Its sends are its own.** It leaves the call's context behind, as a mint's hop built with the call's extensions
   does (`src/headgate/_auth.py:321`), and the retry layer gives it one of its own
   (`src/headgate/_core/_context.py:176-189`, `src/headgate/retry/_transport.py:622`): none of its sends is the call's,
   so the call's `retryable`, `sent` and attempts stay as they were. It travels the client's stack as a mint's hop
   does: its rate budget, the client's retry policy (never the call's `retry=`), and its middleware. A middleware sees
   each of its attempts as a call of its own: `call_view(request).call` is the own request's `CallInfo` (its method and
   URL, no template), not the call's, `attempt` counts the own request's sends, and `remaining` is `None`. No observer
   sees an event for it, and it counts toward `max_redirects`.
6. **Its answer is never the call's.** httpx2 returns the last answer a flow got as the call's. A flow that ends on an
   own request whose answer is an error (`if token.status_code != 200: return`) raises what `raise_for_status()` on that
   answer would, mapped as in 4; one that ends on an own request's success raises `TypeError` naming the flow, saying to
   yield the call's request after it.
7. **Kept out of cassettes.** While an own request is in flight the client marks the context as a mint does
   (`AUTH_SENDING`, which replaces `MINT_IN_FLIGHT`), and a `CassetteFilter` refuses it whether or not it is built
   with `replaying=True`: its hooks raise `AssertionError` before vcrpy sends it on
   (`src/headgate/testing/_recording.py:131-134`), and so does the filter given as middleware, by the own request's mark
   (`:159-160`), naming the recipe. Neither its request nor its answer reaches a cassette, and no replay sends it to
   the network. `replaying=` keeps its meaning for a mint's hop (2.8). The recipe, since a cassette holds the API's
   calls:

   ```python
   # Record with a token obtained beforehand, replay with any: the filter takes Authorization out of the cassette,
   # and vcrpy matches requests without it. An own request, or a mint when replaying, fails the test.
   auth = BearerAuth(os.environ.get("REGISTRY_TOKEN", "test-token"))
   CASSETTES = CassetteFilter(auths=(auth,), replaying=True)
   ```

   The flow's own request itself is tested against a `FakeTransport`, which records nothing. An SDK whose auth sends
   requests of its own takes an `auth=` for its tests; a `CachedTokenAuth` is replayed seeded, as before. The guide's
   pytest-recording recipe builds the filter with `replaying=True` when pytest-recording's `record_mode` is `"none"`,
   its default, so what a vendor library sends from inside a flow (3.3) is refused on replay rather than sent live.
8. **A mint's hops are own requests.** `CachedTokenAuth` marks each request its mint yields (`_prepare_hop`, called at
   `src/headgate/_auth.py:1704`), so a mint writes no marker, and `own_request()` refuses one (section 1): one spelling.
   Its hops get 1 to 7, 7 as today: a recording leaves a mint's hop out, and a filter built with `replaying=True`
   refuses it. 2 is the trust they had in 0.16.0, with no declaration: the origin the mint addressed is trusted for the
   hop (`CHAIN_ORIGIN`, `src/headgate/security/_credentials.py:172-178`), and 1 holds its redirects to that origin, as
   0.16.0 did; what a hop copied of the call's credentials (`Authorization`, `Proxy-Authorization`, `Cookie`, the names
   its auth declares, as the bearer a re-mint copies) is withheld there now too, and nothing else it carries, so a
   header the mint sets to the client's value (a provider's `X-Client-Id`) reaches its token host, as in 0.16.0. Only a
   hop `CachedTokenAuth` prepared, or a request a flow marked, gets that trust; a request that sets
   `headgate.chain_origin` itself gets none. The premise for a mint is that it takes its token host from configuration,
   never from `request.url`: a mint is handed the call's request and nothing of its answers
   (`src/headgate/_auth.py:1700`), but a call's URL may be a server's (a next page on another origin), and a mint that
   builds its token URL from it hands that server what it sends (open question 1). A flow's own request often answers a
   server's challenge, so it carries its declaration instead (2). A mint's hop is a hop whichever flow yields it: a flow
   of the caller's that drives a `CachedTokenAuth`'s flow, adding a header on top, sends its hops as the mint's (4.2).
   The mint keeps what is its own: what a vendor SDK sends from inside it is left out of a recording too, what its code
   raises is the token endpoint's failure (`_mint_step`, `src/headgate/_auth.py:1651-1667`), and that failure is shared
   with the calls waiting on it.

### 3. The call's requests, and the flow's own code

1. **Which a request is.** A request a flow yields is the call's when it carries the call's context: the request the
   flow was handed, one built with `extensions=request.extensions`, or a redirect's hop httpx2 built from one
   (`response.request`). It is an own request when it is marked, and the call's own request marked is refused. A request
   built with the call's extensions is the call's unless it is marked, an own request so built included: it is sent,
   counted and recorded as the call's, so a flow marks it. Anything else raises `TypeError` in `_CallerMarking`
   before it is sent:

   > `RegistryAuth.async_auth_flow yielded a request that is neither the call's nor marked as the flow's own: mark a
   > request of the flow's own with self.own_request(request); a rebuild of the call's own request is built with
   > extensions=request.extensions, or changes the call's request in place`

   The call's request with its extensions replaced or cleared gets the middleware's other wording ("add to
   `request.extensions` rather than replacing or clearing it"). The flow is named as `_flow_name` names it
   (`src/headgate/cache/_credentials.py:256-259`). It is the middleware's rule: the call's context is the call's word
   for a request, and the mark the flow's. Rejected: taking an unmarked request for the call's and giving it the
   call's extensions, which fixes a rebuild and leaves every unmarked own request as leaky as today, without a word; and
   taking it for an own request (the first heuristic).
2. **A body the flow wrote goes only to a trusted origin.** A request of the call's whose body the flow wrote (bytes
   in memory that differ from the call's body as the flow was handed it, or a stream other than the call's) is marked
   as an `attach`'s is (`_stamp`, `src/headgate/_auth.py:738-740`), `BODY_STAMPED` naming `Class.async_auth_flow`. The
   guard then sends it only to `base_url`'s origin and trusted ones, and refuses a hop elsewhere that would carry it
   before it is sent (`src/headgate/security/_credentials.py:200-208`), with a message that leads with
   `self.own_request(request)` for a request of the flow's own. A body is judged by its bytes: a rebuild that keeps
   them is not marked, and neither is the caller's streamed upload a flow read and did not change (`await
   request.aread()`, or `requires_request_body = True`), compared once read with what the call's stream gave, where the
   first design stamped it for its new stream, and the API's 307 to a storage origin was refused. A stream the flow
   set of its own is marked, since nothing tells its bytes. A body an `attach` stamped keeps its stamp; a 303's GET
   carries no body. A cassette records the call's requests as they are sent, a body the flow wrote included, as it
   records one an `attach` wrote.
3. **The flow's own code is the flow's.** For a flow headgate does not ship, `_CallerMarking` marks the context as a
   mint does (`AUTH_SENDING` and `MINTING`) while the flow's own code runs, as it does while an own request is in
   flight, never while a request of the call's is: what a vendor library sends from inside the flow is left out of a
   recording, as a mint's vendor request is, and the call's deadline passing then is charged to no breaker. What the
   flow's code raises that is no httpx2 error on a request the flow sent is carried past the client's network-failure
   mapping, as a `stream()` block's is, so no breaker and no `retryable` verdict sees an `OSError` the flow raised, or
   an `httpx2.HTTPError` on a request it did not send (a vendor library's, or one built with none): it is raised as it
   is. An httpx2 error that names a request the flow sent, the call's or one of its own, is that request's failure,
   mapped as before and judged by the call: a body that drops while the flow reads the call's answer (`await
   response.aread()`, or `requires_response_body = True`), or the `ProtocolError` httpx2's `DigestAuth` raises for a
   malformed challenge, is the call's `TransportError`, counted by its origin's breaker. (The first design carried
   every `httpx2.HTTPError` past the mapping; the review showed those raw, never a `ClientError`, with no `retryable`
   and a breaker that never opened.) An `httpx2.HTTPStatusError` is the failure of the request it names: an own
   request's (2.4), or the call's own answer, which the call then goes on with as if the flow had ended on it, so the
   call's `expect=` reads its status. One that names any other request is raised as it is, as is anything else. A flow
   headgate ships (a `CachedTokenAuth`'s, whose `attach` may raise) is left to the mapping as before.
4. **What changes for code that runs today, and what to write:**
   - A token exchange or login of the flow's own: `yield self.own_request(...)`, its headers built fresh rather than
     copied from the call's, and its host declared in `own_request_origins` unless it is `base_url`'s or trusted; or
     the request as a `CachedTokenAuth`'s `mint`, whose host needs neither. One built with the call's extensions is the
     call's: mark it.
   - A request built in the call's place without its extensions (0.14.0's guide allowed it; 0.15.0's says to keep
     them), or a copy of `response.request` without its: `extensions=request.extensions`, or the request changed in
     place. The call's request with its extensions replaced or cleared: add to them.
   - A rebuild that writes a credential into the call's body (a JSON-RPC `auth` field) is refused at a hop to an
     untrusted origin, a 307's or a next page's: trust that origin if the credential is meant for it.
   - A flow that gives up on a failed own request (`if token.status_code != 200: return`): it raises the own request's
     error, where the token host's answer was the call's; catch that error.
   - A flow that ends on a request of its own after the call (a revoke): send that request outside the flow, through
     a client of its own, as a middleware's is (`src/headgate/_middleware.py:60-65`).
   - An own request to a host the SSRF guard refuses under `block_private_hosts` (a metadata token service): send it
     through a client of the flow's own, whose requests 3.3 marks.
   - A token host the flow's request goes to, trusted for it: declare it in `own_request_origins` and take it out of
     `trusted_origins`, which hands it the call's credentials too.
   - A flow that follows its own request's redirect itself: make the call with `follow_redirects=False`, which hands
     the flow the 3xx.
   - A third-party flow that yields a request of its own: a flow of yours drives it and marks each such request.
   - Code that catches `TransportError` for an `OSError` its flow raised: catch the `OSError`.
   - A cassette recorded with an own request or a vendor's request in it holds its secret: re-record it under 2.7's
     recipe, and rotate the secret.

### 4. Interactions

1. **The redirect rule** (`src/headgate/cache/_credentials.py:133-139`, `:173-178`). After a redirect that changed the
   call's method answered it, a later yield of the call's own request (carrying its extensions, with its method and URL)
   is sent as a copy of the last request of the call's the server answered. An own request is never so replaced, and
   never counts as an answer of the call's, as a mint's hop today (`hop`, `:169`, becomes every own request). "Whatever
   else the flow yields goes as it is" now means an own request, or a request carrying the call's extensions with
   another method or URL (the refused GET, `response.request`, re-authenticated); anything else is refused before the
   rule.
2. **`SigningAuth` and `CachedTokenAuth`**, whose flows are final. A `SigningAuth`'s yields only the call's request
   (`src/headgate/_auth.py:1078-1098`). A `CachedTokenAuth`'s yields the call's request, a copy built with its
   extensions (`settled`, `src/headgate/_auth.py:653-659`), whose body `attach` may stamp, and its mint's hops, which
   the base marks (2.8). Neither can yield an unmarked request, and neither changes; nor do the static auths, or
   httpx2's `DigestAuth`, which yield the call's own request. Each keeps the marks its own flow sets (3.3 marks only a
   flow headgate does not ship). A flow of the caller's may drive a `CachedTokenAuth`'s flow, adding a tenant header
   on top: the hops its mint yields come through that flow marked as a mint's, and are sent as a mint's hops
   (`_Flow.own`), as in 0.16.0. The first design took them for unmarked requests of the wrapper's and refused every
   mint, which a test with a seeded token never met.
3. **The guard's declarations.** 0.13.3 held a flow's own request to the auth's declarations
   (`src/headgate/cache/_credentials.py:217-236`), so that a name the guard did not know could not follow it to an
   origin the client does not trust. An own request carries what the flow put on it to the origin it is addressed to
   and no other, so it is held to none, as a mint's hop is held to none (`:169-171`): its `X-Client-Secret` and its
   `?client_id=` need no declaration. The call's requests stay held to them.
4. **Redaction.** Every URL headgate shows, in an error's message, an event or httpx2's log line, has its userinfo
   redacted, and the values of the well-known secret parameters (`client_secret`, `password`, `assertion`,
   `subject_token`, ..., `src/headgate/_url.py:68-118`) and of every parameter an auth or middleware declares. An own
   request's parameters, and a mint's hop's, need no declaration, so no name tells redaction which is a credential:
   their URL is shown with every query value redacted (`sanitize_url(..., every_value=True)`), in an error's message
   and `url`, the relative-URL `ValueError`, and httpx2's log line, which the filter redacts so while the client marks
   an auth's own request as in flight (`AUTH_SENDING`). The first design told a flow to declare such a name in
   `credential_params`; the review showed its `?client_key=` logged in clear without one. A cassette redacts nothing of
   an own request: it never holds one.
5. **The cache.** An own request, a mint's hop included, is sent past the cache: never looked up, never stored. A hop is
   never stored today, since the cache writes only what a call's reader accepted (`src/headgate/_client.py:862`,
   `:912`), but a GET hop is looked up (`src/headgate/cache/_transport.py:755-764`), so an entry a call stored for its
   URL would answer it. A rebuild of the call carries the call's extensions, so the cache keeps each view's and call's
   headers apart.
6. **The retry layer.** An own request is retried on a context of its own under the client's policy, never the call's
   `retry=`: a POST own request is sent again after a 429, a 503 or a dropped connection only with an idempotency key,
   or when nothing of it was written, as any POST. A retry of the call's request never repeats an own request: the flow
   runs above the retry layer, once per call.
7. **Pagination.** Each page of a walk is a call, so a flow that sends its own request on every call sends it on every
   page (a `CachedTokenAuth` mints once for the walk). A next page the server names on another origin is a call there:
   the guard withholds the call's credentials, as today, and a body the flow wrote on the page's request is refused
   there (3.2). An own request the flow addresses from that page's URL (a JSON-RPC login to `request.url`) is refused
   before anything is sent unless the page's origin is trusted or its auth declares it (2.2), so a cursor cannot draw
   the password to its host; at a declared origin it goes with what the flow put on it and nothing else. (The revision
   below sent it anywhere; the first design refused every origin the client had not trusted.) A walk's cassette holds
   its pages, never its own requests.
8. **The breaker.** An own request's failure, a mint's hop's included, is charged as a send of the call's would be when
   the own request went to the call's own origin: a network failure once it reached the network, a 5xx raised as its
   error (2.4, 2.6). One to any other origin is charged to none. On `main` the rule is by order: a failure is charged
   only once the call's own send was dispatched (`src/headgate/_client.py:1314`, `:1560`), and `failed_on_auth_hop`
   exempts a mint's hop wherever it went. So an own request that fails after the call's first send (a 401's realm) is
   charged to the API origin whichever host failed, one that fails before it (a mint, or an own request first) is
   charged to none, and an API whose own token endpoint is down never opens its breaker. The call's deadline passing
   while an own request is in flight, or while the flow's own code runs, is charged to none (`MINTING`, read at
   `src/headgate/_client.py:1591`), as during a mint today, and what the flow's code raises is charged to none (3.3).

### 5. Compatibility

**The release is 0.17.0**: it adds a public method and refuses code that ran, which before 1.0 is a minor release.

- **Added**: `Auth.own_request(request)`, its refusals (section 1), and what an own request gets (section 2), its
  trust at its own origin, timeouts, `User-Agent`, redacted URL and failures of its own among it; and
  `Auth.own_request_origins`, the origins its own requests may go to besides the trusted ones, checked where the client
  is built.
- **Security**, one entry: a flow's own request was sent as any request, so a 307 or 308 re-sent its body to the
  origin the redirect named, headers it copied from the call (the call's own credential among them) reached the origin
  it was addressed to, a body the flow wrote on the call's request followed a redirect or a next page anywhere, its
  query was shown in clear in httpx2's log line and its errors, a mint's hop's too, and a cassette recorded its secret
  and token, and what a vendor library sent from inside the flow. A flow marks its own requests now: such a request
  goes only to `base_url`'s origin, a trusted one, or one its auth declares, so a realm a server names elsewhere is
  refused; it is trusted at its own origin for what the flow put on it alone, so what it carries with the call's values
  is withheld there, one carrying a credential of the call's is refused, the call's `Cookie` anywhere but the call's
  own origin, and a redirect off that origin is refused; its URL is shown with every query value redacted; and it never
  reaches a cassette. A body the flow writes goes only to trusted
  origins, and what its own code sends is left out of a recording. A request built with the call's extensions is the
  call's: an own request so built is marked. A cassette recorded before holds these: re-record it, and rotate the
  secrets it holds.
- **Changed**, one entry each:
  1. 3.1: a request that is neither the call's nor marked is refused, with what that fixed (one cache entry for two
     tenants, a taken POST `retryable`) and what to write, and a request built with the call's extensions is the
     call's, an own request so built included;
  2. 3.2: a body the flow writes on a request of the call's goes only to trusted origins, judged by its bytes, so the
     caller's upload a flow only read is the call's still;
  3. 2.2: an own request's names need no declaration, which ends 0.13.3's rule for a flow's own request, but its
     origin does, unless it is trusted (`own_request_origins`); one carrying a credential of the call's raises
     `TypeError` where it is yielded, unless its origin is trusted with the call's credentials, and the call's `Cookie`
     anywhere but the call's own origin; what it carries with the call's values is withheld at its own origin unless
     that origin is trusted, of a mint's hop the call's credentials alone; and its token host is better declared than
     trusted;
  4. 2.1 and 2.8: an own request's redirect off its own origin is refused, as a mint's hop's is, a trusted origin's
     included, named for the auth, a mint's hop's refusal too, where it was named for the call; a flow follows one
     itself with `follow_redirects=False` on the call;
  5. 2.6: a flow that ends on an own request raises its error, or `TypeError` after a success;
  6. 3.3: what a flow's own code raises is raised as it is, but for an httpx2 error on a request the flow sent, which is
     that request's failure as before, and an `HTTPStatusError` is the failure of the request it names; and what it
     sends through a client of its own is left out of a recording, as a mint's vendor request is, so a replay without
     `replaying=True` sends it on to the network, where it was replayed from the cassette;
  7. 4.8: an own request's failure is charged by its origin, not by when it happened;
  8. 2.4: an own request's answer is handed over read, capped at 1 MiB;
  9. 2.7: a `CassetteFilter` refuses an own request when recording too, where it recorded it as sent, and the guide's
     recipe replays with `replaying=True` whenever vcrpy replays.
- **Fixed**: a `CachedTokenAuth` mint's GET hop was looked up in the client's cache; it, and every own request, is
  sent past it (4.5). `HttpOptions.headers` keeps the `|` and `copy()` its `mappingproxy` had, in the options' entry.

The auth guide's section on a flow's own requests becomes a subsection of "Your own auth", **Requests of the flow's
own**, replacing `docs/auth.md:82-91`: section 3.1's rule in two sentences, the registry flow above, section 2 as a
list of what an own request gets, 3.2 and 3.3 in a paragraph each, and the pointer to `CachedTokenAuth` for a flow
that exchanges a long-lived credential for a token. In the same section, `docs/auth.md:45-55` holds the call's requests
to the declarations and says an own request needs none, and `docs/auth.md:93-103` lists what else a flow yields as an
own request, or the refused GET re-authenticated or copied with its extensions. The other pages follow:

- `docs/auth.md`'s `CachedTokenAuth` section: a mint's hops are its own requests, trusted at their origin, held to it,
  a mint takes its token host from configuration, and `:266` and `:291` say "the mint" where they said "the exchange";
- `docs/security.md:73-77`: 2.1, 2.2, 2.8 and 3.2;
- `docs/testing.md:366-383`: 2.7 and its recipe, the first one's `replaying=` as `record_mode` says, and 3.3's vendor
  request, dropping "is recorded as it is sent";
- `docs/observability.md:110-112`: every own request carries the client's `User-Agent` unless it sets one, and is
  logged with every query value redacted;
- `docs/breaker.md:37`: an own request's failure to another origin than the call's records nothing, and one to the
  call's own origin counts as the call's send would; beside it, what an auth flow's own code raises records nothing,
  but a failure of the call's answer the flow reads counts. `docs/breaker.md:49`: nor does a deadline passing while
  the flow's code runs or an own request is in flight;
- `docs/errors.md:44` and `README.md:418`: `ForbiddenDestinationError` is a hop the SSRF guard refused, or an auth's own
  request or body sent off its origins; `docs/errors.md:68`: no own request counts toward `sent`;
  `docs/errors.md:126`: a failed own request, a mint's included, is reported against its own request;
- `docs/retries.md:71`, `docs/deadlines.md:30`, `docs/rate-budgets.md:44` and `:78`, and
  `docs/configuration.md:300-304`: "an own request, a mint's hop included" where they say "a token mint's hop", and
  configuration.md says what a middleware sees (2.5);
- `docs/design.md:34` and `:87`: "call" where they said "exchange", so the word names one thing.

The docstrings follow: `Auth` (`src/headgate/_auth.py:335-359`); `CachedTokenAuth`'s and `mint`'s (`:1347-1353`,
`:1496`), and the messages and comments that said "exchange" for the mint (`:310`, `:514`, `:1330`, `:1549`, `:1569`),
which say "mint"; `MINTING`'s (`:126`), which says "the client" for the call's send; `ClientConfigurationError` and
`ForbiddenDestinationError` (`src/headgate/_errors.py:366-372`, `:416-426`), the first saying "the mint" for "the
exchange"; `_CallerMarking` (`src/headgate/cache/_credentials.py:119-140`); the guard's module
(`src/headgate/security/_credentials.py:33-38`); and `CassetteFilter`'s (`src/headgate/testing/_recording.py:9-12`).
The private `Client._exchange` keeps its name: it means the call's request and response.

### 6. Test plan

Each test fails on `main`, but for the guards named so. In a new `tests/auth/test_own_requests.py`:

1. `test_own_request_marks_and_returns_the_request`, and `test_own_request_refuses_what_is_no_absolute_request` (a
   `str`, `TypeError`; `"/token"`, `ValueError`; each naming the flow).
2. `test_own_request_names_its_own_host`: a copied `Host` becomes the URL's; a copied `Content-Length` or
   `Transfer-Encoding` raises `TypeError`.
3. `test_own_request_is_refused_while_a_mint_runs`, and `test_an_override_of_own_request_that_does_not_mark_is_refused`.
4. `test_an_own_requests_redirect_off_its_own_origin_is_refused`: a 307 to an untrusted origin, another port, another
   trusted origin and `base_url`'s is refused, nothing sent there, named for the auth and the redirected request;
   `test_an_own_requests_redirect_within_its_own_origin_is_followed`;
   `test_a_mint_hops_redirect_to_a_trusted_origin_is_refused`; and
   `test_a_flow_follows_its_own_requests_redirect_itself_with_follow_redirects_off`.
5. `test_an_own_request_to_a_realm_the_server_named_is_refused`,
   `test_an_own_request_to_a_realm_a_redirect_target_named_is_refused` and
   `test_a_login_to_a_page_another_origin_serves_is_refused`: an own request to an origin neither trusted nor declared
   is refused, nothing of it sent there, named for the auth with its query redacted;
   `test_an_own_request_to_a_realm_its_auth_declares_goes`, end to end;
   `test_an_own_request_to_a_trusted_origin_needs_no_declaration` (`base_url`'s and a trusted origin);
   `test_a_bad_own_request_origins_is_refused_where_the_client_is_built` (a set, a `str`, a non-text entry, a URL, a
   bare host); `test_a_mints_hop_needs_no_declaration_for_its_token_host`;
   `test_an_own_request_is_trusted_at_its_own_origin_for_itself`: a realm on a declared origin, carrying a body, a
   header credential, the call's copied headers or nothing, goes as the flow wrote it, the middleware's key and the
   client's, the view's and the call's headers withheld there;
   `test_a_mints_own_header_with_a_client_wide_value_reaches_its_token_host`,
   `test_an_own_requests_header_with_the_calls_value_is_withheld_at_its_own_origin` and
   `test_a_re_mint_that_copies_the_calls_headers_withholds_the_calls_credentials` (a guard);
   `test_an_own_request_carrying_the_calls_cookie_to_another_origin_is_refused`;
   `test_an_own_request_carrying_a_credential_of_the_calls_is_refused` (a declared header and a declared parameter with
   the call's value); and `test_an_own_request_to_a_trusted_origin_goes_as_written`, on a trusted origin and on
   `base_url`'s.
6. `test_an_own_requests_own_names_need_no_declaration`: `X-Client-Secret` and `?client_id=`.
7. `test_an_own_request_takes_the_calls_timeouts_and_user_agent`: each cut to the deadline; its own `timeout` and
   `User-Agent` win.
8. `test_an_own_requests_answer_arrives_read_and_capped`: `.json()` without `aread()`; past 1 MiB,
   `ResponseTooLargeError` naming the auth and `(own request)`.
9. `test_an_own_requests_network_failure_is_its_own` and `test_an_own_requests_status_error_is_its_own`: a refused
   connection, and `raise_for_status()` on a 401 (`AuthError`, not retryable) and on a 503 with `Retry-After`
   (retryable, its `retry_after`), each named for the auth and its request;
   `test_an_own_requests_url_is_shown_with_every_query_value_redacted` (an own request and a mint's hop, in httpx2's
   log line, the message and `url`), `test_an_own_requests_network_failure_shows_its_query_redacted` and
   `test_a_relative_own_request_shows_its_query_redacted`.
10. `test_an_own_request_to_the_calls_origin_is_charged_as_the_calls_send` (a flow's, a mint's hop's, a 5xx),
    `test_an_own_request_to_another_origin_is_charged_to_none` (before the call's first send and after it), and
    `test_a_deadline_during_an_own_request_charges_no_breaker`.
11. `test_an_own_requests_sends_are_not_the_calls`: a POST call whose own request writes and drops leaves `retryable`
    and `sent` as the call stands; `test_an_own_request_is_retried_under_the_clients_policy`, under the call's
    `retry=None`, one built with the call's extensions and marked included.
12. `test_a_middleware_sees_an_own_request_as_a_call_of_its_own`: `call_view()` names the own request, counts its own
    attempts and has `remaining=None`; an observer sees no event for it.
13. `test_a_flow_that_gives_up_raises_its_own_requests_error` (a 503, `UpstreamStatusError` named for the own request,
    the API origin's breaker untouched), and `test_a_flow_that_ends_on_its_own_requests_success_is_refused`
    (`TypeError`).
14. `test_an_unmarked_request_of_the_flows_own_is_refused`: before it is sent, the message leading with
    `self.own_request(request)`; `test_a_rebuild_without_the_calls_extensions_is_refused`, parametrized over a request
    built without them, the call's with them replaced, and cleared;
    `test_a_copy_of_the_redirected_request_without_its_extensions_is_refused`; and
    `test_marking_the_calls_request_is_refused`.
15. `test_a_body_the_flow_wrote_goes_only_to_a_trusted_origin`: a Zabbix-style call whose body the flow rewrote with
    the session, answered 307 to another origin, is refused before it is sent; so is an unmarked login built with the
    call's extensions on a call to another origin; each message leads with `self.own_request(request)`.
16. `test_a_rebuild_with_the_calls_extensions_is_the_call`: one that keeps the body's bytes is not stamped (its 307 to a
    CDN is followed); one that rewrote the body is stamped `Class.async_auth_flow` (the same-bytes case passes on
    `main`, a guard). `test_a_body_the_flow_read_but_did_not_change_is_the_calls`: the caller's streamed upload a flow
    read to sign (`aread()`, and `requires_request_body`) follows the API's 307 to storage; one it read and rewrote is
    refused there; `test_a_stream_the_flow_set_of_its_own_is_stamped`: a stream of the flow's own around the caller's,
    unread, is stamped (a guard).
17. `test_what_a_flows_own_code_raises_is_its_own`: an `OSError`, an `httpx2.ConnectError` built with no request, a
    `TimeoutError` and a vendor's `HTTPStatusError`, raised as they are, the breaker untouched;
    `test_a_network_failure_on_the_calls_answer_in_the_flow_is_the_calls` (`aread()` and `requires_response_body`: a
    `TransportError` named for the call, retryable, and the breaker opens);
    `test_a_malformed_digest_challenge_is_the_calls_failure`;
    `test_a_flows_status_error_on_the_calls_answer_is_the_calls` (read by the call's `expect=`, its body streamed) and
    `test_a_flows_status_error_on_an_earlier_answer_of_the_calls_is_the_calls`; and
    `test_a_hook_of_a_flow_headgate_ships_is_left_to_the_mapping` (a guard: it passes on `main`).
18. `test_an_own_request_is_never_sent_in_the_calls_place`: POST, 303, GET, 401, an own request, the call; the GET goes
    in the call's place, the own request as written.
19. `test_an_own_request_is_sent_past_the_cache`, a mint's GET hop too: an entry a call stored for its URL answers
    neither.
20. `test_a_walks_page_on_another_origin_gets_only_what_the_flow_sends_there`: the page there gets none of the call's
    credentials, and the login the flow addresses from its URL, to an origin its auth declares, only what the flow put
    on it.
21. `test_a_flow_that_drives_a_cached_token_auth_mints_through_it`: unseeded, the wrapped mint's hop goes to the
    untrusted token host as a mint's, and both calls carry the token and the wrapper's header.

In `tests/testing/test_cassettes.py`:

22. `test_an_own_request_fails_a_recording_and_a_replay`: with `replaying=False` and `True`, through the configuration
    and as middleware, an `AssertionError` naming the recipe before vcrpy sends the own request on, nothing reaching
    the network and nothing of it in the cassette, for a token exchange and a JSON-RPC login.
23. `test_a_flows_own_code_is_left_out_of_the_cassette`: a vendor's own httpx2 client called inside a flow; its request
    is left out of a recording, a filter with `replaying=True` refuses it, and the call's request after it is recorded.
24. `test_the_mark_ends_with_the_own_request`: a recorder hook of the test's own sees an own request marked and the
    call's request after it unmarked, so the call is recorded.
25. `test_a_replay_under_an_auth_that_sends_no_own_request`: 2.7's recipe;
    `test_a_replay_under_once_of_a_recorded_cassette_refuses_an_unseeded_mint` (a guard: what the recipe's `once` case
    rests on).
26. `test_a_refused_mint_is_named_with_every_query_value_redacted`: a replay's refusal of an unseeded mint names its
    hop with every query value redacted (2.4).

Rewritten, since they pin the earlier rule: in `tests/security/test_credential_origins.py`,
`test_an_auths_own_request_carries_its_credentials_to_its_own_origin`,
`test_a_flows_rebuild_of_the_calls_request_is_sent_as_any_request`,
`test_a_chain_marker_trusts_only_an_auths_own_request_at_its_own_origin`, and
`test_a_mint_hops_redirect_off_its_origin_is_refused`, now named for the auth; in `tests/testing/test_cassettes.py`,
`test_an_auths_own_exchange_is_recorded_as_sent_and_replays`, replaced, and
`test_a_flows_rebuild_of_the_calls_request_is_recorded_as_the_call`; in `tests/auth/test_resend_bodies.py`,
`test_a_flow_still_sends_what_it_yields_after_a_redirected_calls_success`; and the own-request cases of
`tests/security/test_own_auth_declarations.py`. Every other test whose flow yields a request of its own marks it, or
builds it with the call's extensions.

### 7. Decisions, and open questions

1. **The marker is `Auth.own_request(request)`**, not final: the yield refuses an override that does not mark
   (section 1). It was `exchange` until the 0.17.0 review.
2. **An own request goes to a trusted or a declared origin, and is trusted there for itself** (2.2): it carries
   there what the flow put on it, and nothing anyone else stamped. The first design refused one to an untrusted origin,
   as `ClientConfigurationError`, which made the token host's trust global; the revision after review sent one
   anywhere, which gave a server-named realm the flow's credential; it now goes where its auth declares
   (`own_request_origins`), refused elsewhere as `ForbiddenDestinationError`, in the guard.
3. **One carrying a credential of the call's is refused where it is yielded** (2.2), as `TypeError`: a name the auth
   declares, or `Authorization`, `Proxy-Authorization` or `Cookie`, with the call's value, to an origin the client does
   not trust with the call's credentials, and the call's `Cookie` to any origin but the call's own. What else it
   carries with the call's values is withheld at its origin unless that origin is trusted; of a mint's hop, the call's
   credentials alone.
4. **A redirect off its own origin is refused** (2.1), a trusted origin's included, a mint's hop's too, named for the
   auth and the redirected request. The first design followed one between trusted origins.
5. **A mint's hops keep the trust of the origin their mint addressed** (2.8), with no declaration, given only to the
   hops `CachedTokenAuth` prepared, whichever flow yields them (4.2), and to the requests a flow marked at an origin
   they may go to.
6. **`own_request()` refuses while a mint runs**: a mint's hops are its own requests already, and one spelling stays
   one.
7. **A request built with the call's extensions is the call's unless marked**; a marked one leaves the call's context
   behind, as a mint's hop does (`src/headgate/_auth.py:321`).
8. **An own request's answer arrives read, capped at 1 MiB** (2.4), as a mint's: a flow's own `aread()` is unbounded,
   and a read that failed there would fail unnamed. Its URL, and a mint's hop's, is shown with every query value
   redacted, since none of its names is declared.
9. **What the flow's own code sends is left out of a recording as a mint's is; an own request is refused in either
   mode** (2.7, 3.3). A mint's vendor request already behaves so, and an own request, which no replay can serve, is a
   mistake under a cassette whenever it runs. The guide's recipe replays with `replaying=True` whenever vcrpy
   replays: under `none`, and under `once` over an existing cassette.
10. **An httpx2 error on a request the flow sent is that request's failure** (3.3), as before; only what is not is the
    flow's own. A body the flow only read is the call's still (3.2), judged by its bytes once read.
11. **The release is 0.17.0** (section 5), not 0.16.1: 0.13.3 refused code that ran in a patch release, but this adds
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
  `failed_on_auth_hop` are renamed for what they now cover (they became `AUTH_HOP`, `SENT_BY`, `AUTH_SENDING`,
  `MINTING`, `mint_hop_failure` and `hop_request`). The in-flight mark tells a mint, a flow's own code and an own
  request apart, which the filter (2.7), httpx2's log line (2.4) and `own_request()` (section 1) read.
  `ContextVar.reset` restores the value its token replaced, so `_CallerMarking` sets each mark in a block that spans no
  other layer's, marks only a flow headgate does not ship (a `CachedTokenAuth`'s mint marks itself), and leaves a call's
  own send as the call found it, so a client called from inside another's mint stays marked.
- Making the chain origin's trust (2.8) a mark no user code can write, such as a private object; charging an own
  request's failure (4.8) by the failing request's own origin and progress, not the call's; carrying what the flow
  raises past the mapping, and taking an answer the flow raised on as the call's, from wherever the flow raised.
- A mint's hop stays prepared and read by the mint (`src/headgate/_auth.py:1704-1705`) and passes `_CallerMarking` as
  it does today.
- The wording of every message, which names the flow, what it did and what to write, and test layout, as long as each
  behavior above has a test that fails without the change.
