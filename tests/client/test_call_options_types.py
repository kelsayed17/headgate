# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""The type checker lets a wrapper typed on the call options forward them, and refuses the removed override values."""

from __future__ import annotations

import asyncio
import sys
from textwrap import dedent, indent
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

_PRELUDE = dedent(
    """
    from typing import LiteralString, Unpack

    from headgate import CallOptions, Client, Paginated, RequestOptions, nothing
    from headgate.pagination import NextUrl

    PAGES = NextUrl[object, None](nothing, items=lambda _page: (), next=lambda _page: None)


    async def probe(c: Client, url: LiteralString) -> None:
    """
)


async def _check(path: Path, body: str) -> tuple[int | None, str]:
    """Type check a module whose ``probe`` runs *body*, and return the checker's exit code and its output."""
    module = path / "probe.py"
    module.write_text(_PRELUDE + indent(dedent(body), "    "))
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "ty", "check", str(module), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    stdout, stderr = await process.communicate()
    return process.returncode, stdout.decode() + stderr.decode()


async def test_a_wrapper_forwards_the_call_options(tmp_path: Path) -> None:
    """Forward ``**options: Unpack[CallOptions]`` to a verb and to ``paginate``."""
    code, out = await _check(
        tmp_path,
        """
        async def fetch(**options: Unpack[CallOptions]) -> None:
            await c.get(url, expect=nothing, **options)
            c.paginate(url, pager=PAGES, **options)

        async def send(**options: Unpack[RequestOptions]) -> None:
            await c.post(url, expect=nothing, **options)

        await fetch(retry=None, follow_redirects=False, cache_ttl=None)
        await send(retry=None, follow_redirects=False)
        """,
    )

    assert code == 0, out


async def test_a_verb_the_cache_never_stores_takes_no_cache_ttl(tmp_path: Path) -> None:
    """Refuse ``cache_ttl=`` on POST, PUT, PATCH, DELETE and QUERY, which no cache stores, and accept it on GET."""
    code, out = await _check(
        tmp_path,
        """
        await c.post(url, expect=nothing, cache_ttl=5)
        await c.put(url, expect=nothing, cache_ttl=5)
        await c.patch(url, expect=nothing, cache_ttl=5)
        await c.delete(url, expect=nothing, cache_ttl=5)
        await c.query(url, expect=nothing, cache_ttl=5)
        await c.get(url, expect=nothing, cache_ttl=5)
        await c.head(url, expect=nothing, cache_ttl=5)
        """,
    )

    assert code != 0, out
    assert out.count("unknown-argument") == len(("post", "put", "patch", "delete", "query")), out


async def test_stream_options_leave_out_what_a_stream_never_buffers(tmp_path: Path) -> None:
    """Refuse forwarding a verb's options to ``stream``, which takes no ``cache_ttl`` or ``max_response_bytes``.

    Neither of its forms, a GET or HEAD stream's and one with a body, takes either; a GET's own options forward.
    """
    code, out = await _check(
        tmp_path,
        """
        from headgate.streaming import EventOptions

        async def opened(**options: Unpack[CallOptions]) -> None:
            async with c.stream(url, **options):
                pass

        async def forwarded(**options: Unpack[EventOptions]) -> None:
            async with c.stream(url, **options):
                pass
        """,
    )

    assert code != 0, out
    assert out.count("error[") == 1, out
    assert "No overload of bound method `Client.stream` matches arguments" in out, out
    forms = [line for line in out.splitlines() if line.startswith("info:   (self")]
    assert len(forms) == len(("GET or HEAD", "with a body")), out
    assert not [form for form in forms if "cache_ttl" in form or "max_response_bytes" in form], out


async def test_the_old_override_values_do_not_type_check(tmp_path: Path) -> None:
    """Refuse ``retry=True``, ``retry=False`` and ``follow_redirects=None`` on a call and on a view."""
    code, out = await _check(
        tmp_path,
        """
        await c.get(url, expect=nothing, retry=True)
        await c.get(url, expect=nothing, retry=False)
        await c.get(url, expect=nothing, follow_redirects=None)
        c.with_options(retry=False)
        """,
    )

    assert code != 0, out
    assert out.count("error[invalid-argument-type]") == len(("True", "False", "None", "the view's False")), out


async def test_a_get_a_head_an_event_stream_and_a_walk_take_no_idempotency_key(tmp_path: Path) -> None:
    """Refuse ``idempotency_key=`` where the runtime refuses it, and take it on every verb with a body and a stream."""
    code, out = await _check(
        tmp_path,
        """
        await c.get(url, expect=nothing, idempotency_key="k")
        await c.head(url, expect=nothing, idempotency_key="k")
        c.events(url, idempotency_key="k")
        c.paginate(url, pager=PAGES, idempotency_key="k")
        await c.post(url, expect=nothing, idempotency_key="k")
        await c.put(url, expect=nothing, idempotency_key="k")
        await c.patch(url, expect=nothing, idempotency_key="k")
        await c.delete(url, expect=nothing, idempotency_key="k")
        await c.query(url, expect=nothing, idempotency_key="k")
        c.stream(url, method="POST", idempotency_key="k")
        """,
    )

    assert code != 0, out
    assert out.count("error[unknown-argument]") == len(("get", "head", "events")), out
    assert out.count("error[no-matching-overload]") == len(("paginate",)), out
    assert out.count("error[") == len(("get", "head", "events", "paginate")), out


async def test_none_type_checks_only_where_the_runtime_takes_it(tmp_path: Path) -> None:
    """Take ``None`` for an option that can be off, and refuse it for one that cannot, on a call and on a view."""
    code, out = await _check(
        tmp_path,
        """
        await c.get(url, expect=nothing, params=None, deadline=None, retry=None, cache_ttl=None)
        await c.post(url, expect=nothing, body=None)
        c.with_options(deadline=None, retry=None)
        await c.get(url, expect=nothing, headers=None)
        await c.get(url, expect=nothing, timeout=None)
        await c.get(url, expect=nothing, max_response_bytes=None)
        await c.post(url, expect=nothing, idempotency_key=None)
        c.with_options(headers=None)
        c.with_options(timeout=None)
        """,
    )

    assert code != 0, out
    refused = ("headers", "timeout", "max_response_bytes", "idempotency_key", "the view's headers", "its timeout")
    assert out.count("error[invalid-argument-type]") == len(refused), out
    assert out.count("error[") == len(refused), out


async def test_a_walk_names_its_items_first_and_its_page_type_only_when_it_matters(tmp_path: Path) -> None:
    """Accept ``Paginated[object]`` and ``Paginated[object, None]`` for a walk, and refuse the page type first."""
    code, out = await _check(
        tmp_path,
        """
        items: Paginated[object] = c.paginate(url, pager=PAGES)
        both: Paginated[object, None] = c.paginate(url, pager=PAGES, max_pages=2, on_limit="stop")
        flipped: Paginated[None, object] = c.paginate(url, pager=PAGES)
        """,
    )

    assert code != 0, out
    assert out.count("error[") == 1, out
    assert "flipped" in out, out
