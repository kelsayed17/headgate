# Pagination

`client.paginate(url, *, pager, payload=None, max_pages=None, on_limit="raise", **options)` follows a paginated
endpoint and returns a `Paginated[I, P]`: `async for` yields the items `I`, and `.pages()` yields the pages `P`. The
item type comes first, and the page type defaults to `object`, so a method that returns a walk of issues is annotated
`-> Paginated[Issue]`, or `-> Paginated[Issue, IssuePage]` when its callers read the pages too. Each page is a GET through the
whole stack (rate budget, retries, breaker, cache, credential rules), fetched only when the iteration reaches it. An
endpoint that takes its search as a request body is walked with POSTs instead, given that body as `payload=`: see
[Walks of POSTs](#walks-of-posts).

A pager's first argument is the reader of its pages, a `Reader` or an `Expect`, so the type checker knows the page type
before it reads the functions after it: a lambda's use of the page is checked against `Page` (`page.dta` is an error),
and the walk's item type is inferred from what it returns. What a lambda returns is not checked against what the pager
needs, though: `items=lambda page: page`, a page where a sequence of items goes, type-checks, and only the walk finds
it out. A function with annotations, `def items_of(page: Page) -> list[Item]`, is checked whole.

<!-- docs-test: check -->
```python
from headgate.msgspec import reader
from headgate.pagination import Cursor

ITEM_PAGES = Cursor(reader(Page), items=lambda page: page.data, next=lambda page: page.next_cursor, param="after")

async for item in client.paginate("items", pager=ITEM_PAGES, params={"limit": 100}):
    ...
```

Nothing is fetched until iteration starts, no page is kept once the iteration moves past it, stopping early fetches
nothing more, and iterating again starts again from the first page. A page that leads back to a request already made
(a cursor or next URL that repeats) raises `ClientError` instead of looping forever, naming the request as it would be
sent, its params merged into the URL's own query, the cursor among them. A request is remembered by its URL,
as written and as sent, its params and, for a POST, the bytes its body is sent as, so two bodies are one page exactly
when they are sent alike. A pager that computes each next request by counting (`Offset`, `PageNumber`, `BodyOffset`)
sends requests that never repeat, so a server that ignores its paging parameter would answer the same page forever: a
page with items whose body repeats an earlier page's raises `ClientError` too. A pager that reads its next request
from the page or the response (a cursor, a link) needs no such check, since an identical body gives it an identical
next request, and its pages may hold identical data. A pager of your own that counts says so with one line,
`counts_pages: ClassVar[bool] = True`, and gets the same check; a `counts_pages` that is no `bool`, such as `1`, raises
`TypeError` from `paginate`. A walk remembers a fixed-size digest of each, for its last 4096 pages.

`Paginated` is the class of the walk itself, so a traceback names it: `await client.paginate(...)` raises
`TypeError: 'Paginated' object can't be awaited`, and a plain `for` that it is not iterable. Iterate with `async for`,
or `await` its `collect()`.

## Collecting into a list

`await walk.collect()` returns every item as a list. `collect(max_items=n)` returns at most the first `n`, and stops as
soon as it has them: the page after the one that filled the list is never requested.

<!-- docs-test: check -->
```python
everything = await client.paginate("items", pager=ITEM_PAGES).collect()
first_250 = await client.paginate("items", pager=ITEM_PAGES).collect(max_items=250)
```

`max_items=0` returns `[]` without a request, and a negative count raises `ValueError`. Use `max_items` to bound how
many **items** you get back, and a [page budget](#a-page-budget) to bound how many **requests** a walk may make; when
both apply, a `PageLimitError` is raised only if the budget runs out before `max_items` is reached.

## A page budget

A walk ends at its last page, but a server bug, an unordered dataset or a too-broad filter can keep naming new pages
for as long as you keep asking. `max_pages=` bounds the walk:

<!-- docs-test: check -->
```python
from headgate.errors import PageLimitError

orders = client.paginate("orders", pager=ORDER_PAGES, max_pages=50)
try:
    async for order in orders:
        ...
except PageLimitError as exc:
    print(f"stopped after {exc.pages} pages: the result is incomplete")
```

- **`on_limit="raise"`** (the default) raises `PageLimitError`, a `ClientError`, once the budget is spent with pages
  still to come. The pages within the budget were already yielded; `exc.pages` says how many. A caller cannot mistake
  a cut-short walk for a complete one.
- **`on_limit="stop"`** ends the walk at the budget instead, for a caller that wants only the first pages:
  `max_pages=5, on_limit="stop"`. It needs a `max_pages`, so `on_limit="stop"` alone raises `ValueError`.
- `max_pages` is `None` (no budget) or an `int` of at least 1. A `bool` or another kind raises `TypeError`, and `0`
  raises `ValueError`, before anything is sent.
- A walk whose last page falls within the budget, or exactly on it, is unaffected.

Set the budget where the client calls `paginate`, so every caller of that endpoint gets it.

A walk of POSTs takes its body as `payload=` (see [Walks of POSTs](#walks-of-posts)), and no `body=`: a walk's body is
the value its pager rewrites, not one encoded body. Its `params=` are the first page's query parameters, merged into
the URL's own query as a verb's are, and a pager's parameter is added to them. A pager's reader may be an `Expect`: a
page can be a declared answer like any other. Every other option applies to each page as it does to one `get` (or one
`post`, in a walk of POSTs): `follow_redirects=False` makes a page's redirect raise as its 3xx, and `cache_ttl=` is each
page's cache lifetime, which a page with a body, a POST no cache stores, refuses with `ValueError`.

## Strategies

| Strategy | The next page is | Last page |
| --- | --- | --- |
| `Cursor(read, items=, next=, param=)` | the same request with `param` set to the cursor `next(page)` returns | `next` returns `None` or `""`, or a page with no items |
| `Offset(read, items=, page_size=, param="offset", size_param=None, start=0, total=None)` | the same request with `param` advanced by the items this page held | a page with fewer items than the page size, or one that reaches `total` |
| `PageNumber(read, items=, more=, param="page", start=1)` | the same request with `param` one higher | `more` returns `False`, or a page with no items |
| `LinkHeader(read, items=)` | the target of the response's `Link: <...>; rel="next"` (RFC 8288), unless its `anchor` names another resource | no `rel="next"` link, or a page with no items |
| `NextUrl(read, items=, next=)` | the URL `next(page)` returns, absolute or relative | `next` returns `None` or `""`, or a page with no items |
| `BodyCursor(read, items=, next=, put=)` | the same POST with its body `put(body, cursor)` | as `Cursor` |
| `BodyOffset(read, items=, page_size=, offset=, put=, total=None)` | the same POST with its body `put(body, offset(body) + items)` | as `Offset` |

A page with no items ends a `Cursor`, `PageNumber`, `LinkHeader` or `NextUrl` walk even when it links to another: a link that
advances while returning nothing makes no progress, and following it spends the rate budget for nothing. For an
endpoint that sends empty pages mid-walk, pass `stop_on_empty=False`.

Each hook is checked twice: that it can be called, when the pager is built (a class as `write=` is refused there too,
as `Reader` refuses one, and so is `None` for any hook but `total=` and `write=`, which take it), and what it returns,
where the walk takes it. An `items` that returns no sequence (a
generator included: the strategy counts the items and tests for none; a set or a dict's view is taken), or returns
text or a mapping, whose characters or keys the walk would yield as items, a pager's own `page_items` that returns no
iterable, text or a mapping, a `total` that returns neither an `int` nor `None`, a `next` that returns neither a `str`
(or, for `NextUrl`, an `httpx2.URL`) nor `None`, an `offset` that returns no `int`, and a `write` that returns no
`EncodedBody` raise `TypeError` naming the hook, as a reader's `refuse=` does, rather than fail inside the walk or
send what the hook returned. A `next` that reads a numeric cursor returns its text, `str(cursor)`. Every hook is a
synchronous function, which the walk calls without awaiting: one that returns a coroutine, an `async def`, raises
`TypeError` saying it is async, a `more` (whose coroutine, being truthy, would walk on past the last page) and a `put`
included, and the coroutine is closed unrun, so Python does not warn that it was never awaited.

With `size_param=`, `Offset` sends the page size too, under whatever name the endpoint uses (`limit`, `per_page`,
SODA's `$limit`): your own size there, an int of at least 1 or a string of digits, when your `params=` or else the
URL's own query give one, and `page_size` otherwise. A page shorter than that size is the last. Without `size_param=`,
the page size is yours to send, and the walk steps by `page_size`. The walk starts at the offset your own `params=`
give, else the URL's own query (`"rows?offset=200"` starts at 200, as `params={"offset": 200}` does), else at `start`
(`1` for a 1-based API). Where a page reports how many items the whole walk holds, `total=` reads it, and the walk ends once it has
passed that many items, or at an empty page: it does not ask for the empty page past a last page that happened to be
full, and a server that caps its pages below `page_size` is still walked to the end. A `total` that returns `None` (a count the server gives only as "at least", say) leaves the walk to end at a short page:

<!-- docs-test: run -->
```python
from headgate.msgspec import reader
from headgate.pagination import Offset


def exact_total(page: SearchPage) -> int | None:
    return page.total.value if page.total.relation == "eq" else None


HIT_PAGES = Offset(reader(SearchPage), items=hits_of, page_size=100, param="from", total=exact_total)
```

`PageNumber` asks for page 1, 2, 3 and so on, starting at the page the caller's `params=` name, else the URL's own
query (`"filings?page=3"`), as an int or a string of digits, or at `start` when neither names one; a value there that
is no page number, an empty `"filings?page="` included, raises `ValueError` from `paginate`, which names the URL's
own query when the value came from it. `more` reads from a page whether another follows: a page count, a
`has_more` flag, or a `next` link read only as a yes or no:

<!-- docs-test: run -->
```python
from headgate.msgspec import reader
from headgate.pagination import PageNumber


def more(page: FilingsPage) -> bool:
    return page.next is not None


FILING_PAGES = PageNumber(reader(FilingsPage), items=results_of, more=more)
```

Asking for the next number on your own request, rather than following the link, keeps every page on your URL with your
whole query, where a link the server built may drop a filter, or name another host. A next URL from the wire
(`LinkHeader`, `NextUrl`, or your own pager's) is resolved against the URL that answered, refused when it would take an
`https` walk to plain `http`, and sent as an absolute URL, under the usual rules: credentials go only to [trusted
origins](security.md), and the SSRF guard vets it when it is on. One that resolves to no `http` or `https` URL with a
host (`file:///etc/passwd`, `mailto:ops@example.com`, `ftp://files.example/x`) is the server's bad data: it raises
`ClientError`, `invalid next-page URL after page 1: ...`, naming the page whose response named it, and nothing is sent
to it.

Each strategy is a frozen value holding its reader: build it once, next to the client, as with readers.

## Walks of POSTs

Some endpoints take their search as a request body, so the page token or offset travels in the body too: a search API
that is a POST, or a JSON-RPC call whose arguments carry a cursor. `paginate` walks one when it is given a body as
`payload=`: your own value, which the pager rewrites page by page, so it needs the value, not its bytes. Each page's body
is encoded by the pager's `write=` (a flavor's `writer`): the writer belongs to the endpoint, like the reader and the
pager, so it is built once beside them.

<!-- docs-test: check -->
```python
import msgspec

from headgate.msgspec import reader, writer
from headgate.pagination import BodyCursor, BodyOffset

QUERY = writer(Query)


def with_cursor(query: Query, cursor: str) -> Query:
    return msgspec.structs.replace(query, cursor=cursor)


SEARCH_PAGES = BodyCursor(
    reader(Page), items=lambda page: page.data, next=lambda page: page.next_cursor, put=with_cursor, write=QUERY
)

query = Query(kind="open", limit=100)
async for item in client.paginate("search", payload=query, pager=SEARCH_PAGES):
    ...
```

A body of builtins needs no writer: leave out `write=` and have `put` set the cursor in the dict it is handed and
return it, and each page's body is sent as JSON. `payload=None` is no body, so a method with an optional body makes one call: under a `Cursor` or `Offset` the walk
is then GETs, and the writer goes unused. A body of another type than the pager's, and a body on a GET-only pager
(`LinkHeader`, `NextUrl`), are type errors. A body pager given no body raises `ValueError` from the `paginate` call
itself, before anything is fetched, and so does `body=`, which a walk does not take (its body is `payload=`), with a
`TypeError`.

`BodyCursor` posts the first body as you wrote it, then `put(body, cursor)` with each cursor `next` reads from a page.
`BodyOffset` reads the offset the body carries with `offset(body)`, starts there, and posts `put(body, offset)` past
each full page; as with `Offset`, the page size is yours to put in the body, and a page shorter than `page_size` ends
the walk:

<!-- docs-test: run -->
```python
import msgspec

from headgate.msgspec import reader
from headgate.pagination import BodyOffset


def offset_of(query: Query) -> int:
    return query.offset


def at_offset(query: Query, offset: int) -> Query:
    return msgspec.structs.replace(query, offset=offset)


ROW_PAGES = BodyOffset(reader(list[Row]), items=rows_of, page_size=5000, offset=offset_of, put=at_offset, write=QUERY)
```

`put` is handed a deep copy of the body it builds on, the caller's for the second page and the page before's after
that, so it may change that copy in place, at its top or in a dict it nests, and return it
(`body["cursor"] = cursor; return body`), or return another body. The caller's body is never changed under it, so
each iteration of the walk starts from it as written. A body `copy.deepcopy` cannot copy, such as one holding a lock,
fails the walk at the page that copies it with a `TypeError` naming `put=`, `payload=` and the body's type, with
deepcopy's own error chained.
`Cursor` and `Offset` page a POST as well, by query parameter, sending the same body with each page: give them the
body's writer, as in `Cursor(reader(Page), ..., write=QUERY)`, and pass `payload=`, or leave the writer out
for builtins sent as JSON. Without a writer, nothing tells the type checker the body's type, so a walk of POSTs of
builtins names it in the pager's type, `Cursor[Item, Page, dict[str, object]]`, and passes a body of that type:

<!-- docs-test: check -->
```python
from headgate.msgspec import reader
from headgate.pagination import Cursor

OPEN_ITEMS = Cursor[Item, Page, dict[str, object]](
    reader(Page), items=lambda page: page.data, next=lambda page: page.next_cursor, param="after"
)

search: dict[str, object] = {"kind": "open"}
async for item in client.paginate("search", payload=search, pager=OPEN_ITEMS):
    ...
```

`Cursor(reader(Page), ...)` alone is a `Cursor[Item, Page, None]`, a pager of GETs, which the type checker refuses
beside a `payload=`, though the walk runs. `LinkHeader` and `NextUrl` refuse a body, since the URL a response names is
fetched with a GET; `BodyCursor` and `BodyOffset` refuse a walk with no body, since there is nothing for them to
rewrite.

Each page is then a `post` in every respect: the same stack, the pager's reader (with its declared answers), breaker and
page budget. That includes the [retry rule](retries.md) for a method that is not idempotent: a POST page that fails
after it was sent is not re-sent unless something makes that safe. Opt in with
`CallPolicy(idempotency=IdempotencyKeys())`, which stamps a fresh key on each page (and the same key on that page's
re-sends), or, for a read that merely travels as a POST, with `retry=RetryPolicy(methods=IDEMPOTENT_METHODS |
{"POST"})`. `paginate()` takes no `idempotency_key=` on any walk, so it raises `TypeError`: a GET page is safe, so a key
means nothing on it, and on a walk of POSTs every page would carry it. The key's header in `headers=` (the call's, a
view's or the client's) is refused on a walk of POSTs with `ValueError`, for that reason: a server that honors one key
would answer each page with the first.

## A pager of your own

A scheme the strategies do not cover implements the `Pager[I, P]` protocol (`Pager[I, P, B]` for a walk of POSTs whose
bodies are of type `B`), items first as in `Paginated[I, P]`, with a `read` that reads its pages. One that encodes its
walk's bodies subclasses `WritingPager[I, P, B]` and gives it a `write` too:
a pager writes bodies because it says so, not because it has an attribute of that name. A scheme one of the strategies
nearly covers subclasses that strategy instead and overrides the hook that differs (`first`, `page_items` or
`next_page`): a walk calls a pager's hooks and nothing else, so the override is what runs.

<!-- docs-test: run -->
```python
from dataclasses import dataclass

import httpx2

from headgate import Reader
from headgate.pagination import PageRequest


@dataclass(frozen=True, slots=True)
class HeaderTokens:
    """Pages linked by a token the response sends in a header, sent back as the query parameter ``token``."""

    read: Reader[list[Item]]

    def first(self, request: PageRequest) -> PageRequest:
        return request

    def page_items(self, page: list[Item]) -> list[Item]:
        return page

    def next_page(self, page: list[Item], request: PageRequest, response: httpx2.Response) -> PageRequest | None:
        token = response.headers.get("X-Next-Page-Token")
        return None if token is None else request.with_param("token", token)
```

A pager that encodes its walk's bodies subclasses `WritingPager` instead, which makes its methods abstract, so leaving
one out is an error when the pager is built rather than a `None` mid-walk. It declares `read` and `write`, which the
subclass gives: frozen dataclass fields named `read` and `write`, as the strategies have, slotted or not, or
properties. `paginate` refuses a writing pager without either with a `TypeError`. Here the writer has no default, since this endpoint's
bodies are not builtins (`SearchPages(read=reader(NumberedPage), write=writer(NumberedQuery))`):

<!-- docs-test: run -->
```python
from dataclasses import dataclass
from typing import override

import httpx2
import msgspec

from headgate import Reader, Writer
from headgate.pagination import PageRequest, WritingPager


class NumberedQuery(msgspec.Struct, frozen=True):
    kind: str
    page: int = 1


class NumberedPage(msgspec.Struct, frozen=True):
    items: list[Item]
    number: int
    total_pages: int


@dataclass(frozen=True, slots=True, kw_only=True)
class SearchPages(WritingPager[Item, NumberedPage, NumberedQuery]):
    """Pages of a search whose body carries the page number."""

    read: Reader[NumberedPage]
    write: Writer[NumberedQuery]

    @override
    def first(self, request: PageRequest[NumberedQuery]) -> PageRequest[NumberedQuery]:
        return request

    @override
    def page_items(self, page: NumberedPage) -> list[Item]:
        return page.items

    @override
    def next_page(
        self, page: NumberedPage, request: PageRequest[NumberedQuery], response: httpx2.Response
    ) -> PageRequest[NumberedQuery] | None:
        if request.payload is None or page.number >= page.total_pages:
            return None
        return request.with_payload(msgspec.structs.replace(request.payload, page=page.number + 1))
```

A pager reads every page with its `read` and speaks `PageRequest`: `paginate` builds the first from its URL, `params=`
and `payload=`, `first` prepares it once (so its refusals raise from `paginate`, and it depends on the request alone),
and the pager returns each next. `PageRequest(url, params)` is the GET for one page, and `PageRequest(url, params,
payload=)` the POST, each sent as a verb sends its URL and `params=`: the URL's own query kept, with the params merged
into it. A pager that returns a next URL it read from the wire wraps it in `httpx2.URL`, absolute or relative, and
returns it as it is: the walk resolves it against the URL that answered the page, refuses a step from `https` to
`http`, and raises `ClientError` for one that is no `http` or `https` URL with a host, for every pager. A literal or a
t-string is as valid as in a verb. How a body is sent is the walk's, not the
request's: a writing pager's `write` encodes every page's body, whatever request the pager returns. Every page with a
body is held to the same rules as the first, so a pager that turns a walk of GETs into POSTs halfway raises
`ValueError` from the iteration if its body cannot be sent. `with_param(name, value)` returns a request with one query
parameter set, and `with_payload(payload)` with another payload. `next_page` sees the page, the request that fetched it
and the response (for its headers).

A pager that follows a next URL the page names, and keeps the caller's filters on every page, passes them on beside
it, `PageRequest(httpx2.URL(next_url), filters)`, and the cursor in that URL goes out with them. A name both give takes
the params' value, so the params passed on leave out the cursor's own name. Passed on whole, the params of a walk
resumed from a saved cursor (`params={"cursor": saved}`) would send that cursor on every page: the second page would be
the first again, and the walk would raise a pagination loop.

<!-- docs-test: run -->
```python
from dataclasses import dataclass

import httpx2

from headgate import Reader
from headgate.pagination import PageRequest


@dataclass(frozen=True, slots=True)
class NextFilings:
    """Pages whose body names the next page's URL, its cursor in the query, walked with the caller's filters."""

    read: Reader[FilingsPage]

    def first(self, request: PageRequest) -> PageRequest:
        return request

    def page_items(self, page: FilingsPage) -> list[Item]:
        return page.results

    def next_page(self, page: FilingsPage, request: PageRequest, response: httpx2.Response) -> PageRequest | None:
        if page.next is None:
            return None
        filters = {name: value for name, value in (request.params or {}).items() if name != "cursor"}
        return PageRequest(httpx2.URL(page.next), filters)
```

What a pager's own hooks return is checked where the walk takes it, as a strategy's are, each a `TypeError` naming the
class and the method: a `first` that returns no `PageRequest` (a forgotten `return`) raises from `paginate`, and a
`next_page` that returns neither a `PageRequest` nor `None`, such as a bare `httpx2.URL`, raises from the iteration, as
a `page_items` that returns no iterable, text (a `str` or `bytes`, whose characters the walk would yield) or a mapping,
does. An `async def` hook raises saying it is async, as a strategy's does.
