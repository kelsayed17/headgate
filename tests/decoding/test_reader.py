# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""``Reader``: a class around a function, so ``expect=`` refuses a model class, a type or a bare function."""

from __future__ import annotations

import copy
import functools
import pickle
import re
from typing import TYPE_CHECKING, Any, cast

import httpx2
import msgspec
import pytest

import headgate
import headgate.errors
import headgate.msgspec
import headgate.pydantic
from headgate import (
    Client,
    Expect,
    HttpOptions,
    Reader,
    as_bytes,
    as_events,
    as_json,
    as_text,
    body_reader,
    nothing,
    reader_for,
)
from headgate.cache import conditional
from headgate.errors import ResponseParseError
from headgate.msgspec import CODEC
from headgate.testing import FakeTransport

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


class Order(msgspec.Struct, frozen=True):
    """A decoded body."""

    id: int


def _plain(resp: httpx2.Response, /) -> int:
    """Return *resp*'s status: a reader's function, not a reader."""
    return resp.status_code


#: What a reader is mistaken for, each with how a refusal names it.
_NOT_READERS = pytest.mark.parametrize(
    ("value", "named"),
    [
        (str, "the class str"),
        (Order, "the class Order"),
        (list[Order], "the type list[Order]"),
        (_plain, "function"),
        (lambda resp: resp, "function"),
    ],
    ids=["str", "class", "type", "function", "lambda"],
)


def test_a_reader_calls_its_function_with_the_response() -> None:
    """Hand the response to the function the reader wraps, and return what it returns."""
    assert Reader(lambda r: r.status_code)(httpx2.Response(201)) == httpx2.codes.CREATED


def test_a_readers_repr_names_its_function() -> None:
    """Name a reader after its function, a partial after the function it fixes, or by the name it was given."""

    def orders(r: httpx2.Response, /, *, page: int = 0) -> int:
        return r.status_code + page

    assert repr(Reader(orders)) == "Reader(orders)"
    assert repr(Reader(orders, name="rows")) == "Reader(rows)"
    assert repr(Reader(functools.partial(orders, page=1))) == "Reader(orders)"


def _decode_status(content: bytes, /) -> int:
    """Read a body of digits: a decoder ``pickle`` names by its module."""
    return int(content)


@pytest.mark.parametrize(
    "made",
    [
        lambda: Reader(_plain),
        lambda: Reader(functools.partial(_plain), name="status"),
        lambda: Reader(lambda resp: resp.status_code),
        lambda: as_json,
        lambda: body_reader(_decode_status),
    ],
    ids=["function", "partial", "lambda", "as-json", "body-reader"],
)
def test_a_reader_is_its_own_copy(made: Callable[[], Reader[object]]) -> None:
    """Copy and deep-copy a reader as itself: it holds a function, which it never changes.

    ``copy.copy(reader) != reader`` held of every reader, so a deep copy of an ``Expect`` or a pager was not equal to
    it.
    """
    read = made()

    assert copy.copy(read) is read
    assert copy.deepcopy(read) is read
    assert copy.deepcopy({"ok": read}) == {"ok": read}


def test_two_readers_of_one_function_under_one_name_are_equal() -> None:
    """Compare and hash readers by their function and their name, so one rebuilt from a pickle equals its original."""
    assert Reader(_plain) == Reader(_plain)
    assert hash(Reader(_plain)) == hash(Reader(_plain))
    assert Reader(_plain) != Reader(_plain, name="status")
    assert Reader(_plain) != Reader(lambda resp: resp.status_code, name="_plain")
    assert Reader(_plain) != _plain


@pytest.mark.parametrize(
    "read",
    [as_json, as_bytes, as_text, as_events, nothing, body_reader(_decode_status), Reader(_plain)],
    ids=["as-json", "as-bytes", "as-text", "as-events", "nothing", "body-reader", "reader"],
)
def test_a_reader_of_functions_pickle_names_pickles(read: Reader[object]) -> None:
    """Pickle every reader headgate ships, and one of a module's functions: ``as_json`` held a local function.

    A reader's state is its function and its name, so the reader ``pickle`` rebuilds equals the original.
    """
    assert b"Reader" in pickle.dumps(read)


def test_a_reader_of_a_callable_without_a_name_is_named_by_its_type() -> None:
    """Name a reader over a callable object, which has no ``__name__``, after the object's class."""

    class Rows:
        def __call__(self, resp: httpx2.Response, /) -> int:
            return resp.status_code

    assert repr(Reader(Rows())) == "Reader(Rows)"


def test_a_codec_readers_repr_names_the_type() -> None:
    """Name a codec's reader after the codec's class and the type it decodes, ``None`` included."""
    assert repr(reader_for(CODEC, list[Order])) == "Reader(MsgspecCodec list[Order])"
    assert repr(reader_for(CODEC, None)) == "Reader(MsgspecCodec None)"


def test_a_body_readers_repr_names_its_decode() -> None:
    """Name a body reader after the function that decodes its bytes."""

    def statements(content: bytes, /) -> bytes:
        return content

    assert repr(body_reader(statements)) == "Reader(statements)"


@pytest.mark.parametrize(("value", "named"), [(42, "int"), (None, "NoneType")], ids=["number", "none"])
def test_a_reader_refuses_what_is_not_callable(value: object, named: str) -> None:
    """Refuse to wrap what cannot be called, where it is written rather than at the first response."""
    with pytest.raises(TypeError, match=re.escape(f"Reader takes a function of the response (got {named})")):
        Reader(cast("Any", value))


def test_the_old_builders_are_gone() -> None:
    """Export no old builder beside the new: ``reader_for``, ``writer_for`` and a flavor's ``reader`` and ``writer``."""
    for name in ("json_reader", "json_writer", "decoder_for", "encoder_for"):
        assert not hasattr(headgate, name), name
    for flavor in (headgate.msgspec, headgate.pydantic):
        for name in ("decoder", "encoder"):
            assert not hasattr(flavor, name), (flavor.__name__, name)
    for name in ("RefusalCheck", "RefusedError"):
        assert name not in vars(headgate), name
    assert hasattr(headgate, "ResponseCheck")
    assert headgate.errors.RefusedError.__module__ == "headgate.errors"


def test_stock_readers_are_readers() -> None:
    """Ship ``nothing``, ``as_bytes``, ``as_text`` and ``as_events`` as readers, each named after itself."""
    assert isinstance(nothing, Reader)
    assert isinstance(as_bytes, Reader)
    assert isinstance(as_text, Reader)
    assert isinstance(as_events, Reader)
    assert repr(nothing) == "Reader(nothing)"
    assert repr(as_bytes) == "Reader(as_bytes)"
    assert repr(as_text) == "Reader(as_text)"
    assert repr(as_events) == "Reader(as_events)"
    assert not hasattr(headgate, "event_stream")


@pytest.mark.parametrize(
    ("content_type", "body", "text"),
    [
        ("text/plain; charset=iso-8859-1", "naïve".encode("latin-1"), "naïve"),
        ("text/plain; charset=utf-8", "naïve".encode(), "naïve"),
        ("text/csv", b"a,b\n1,2\n", "a,b\n1,2\n"),
    ],
    ids=["latin-1", "utf-8", "no-charset"],
)
def test_as_text_decodes_with_the_charset(content_type: str, body: bytes, text: str) -> None:
    """Return the body as text, decoded by the response's own ``charset``."""
    assert as_text(httpx2.Response(200, headers={"content-type": content_type}, content=body)) == text


#: Each place a reader goes, built with a value, and the option the refusal names.
_READER_PLACES = pytest.mark.parametrize(
    ("build", "option"),
    [
        (Expect, "ok"),
        (lambda value: Expect(nothing).on(404, value), "read"),
        (conditional, "reader"),
    ],
    ids=["ok", "on", "conditional"],
)


@_NOT_READERS
@_READER_PLACES
def test_expect_refuses_a_callable_that_is_not_a_reader(
    build: Callable[[Any], object], option: str, value: object, named: str
) -> None:
    """Refuse a class, a type or a bare function where a reader goes, naming the option and what it got."""
    with pytest.raises(TypeError) as caught:
        build(cast("Any", value))
    assert str(caught.value) == f"{option}= takes a Reader (got {named})"


@_READER_PLACES
def test_a_reader_place_given_none_names_nothing(build: Callable[[Any], object], option: str) -> None:
    """Refuse ``None`` where a reader goes, saying to pass ``nothing``, the reader of a body that is ignored."""
    with pytest.raises(TypeError) as caught:
        build(None)
    assert str(caught.value) == (
        f"{option}= takes a Reader (got NoneType): pass {option}=nothing for a response whose body is ignored"
    )


#: Each call that takes ``expect=``, given one.
_CALLS: dict[str, Callable[[Client, Any], Awaitable[object]]] = {
    "get": lambda c, e: c.get("x", expect=e),
    "post": lambda c, e: c.post("x", expect=e),
    "put": lambda c, e: c.put("x", expect=e),
    "patch": lambda c, e: c.patch("x", expect=e),
    "delete": lambda c, e: c.delete("x", expect=e),
    "head": lambda c, e: c.head("x", expect=e),
}


#: What a reader goes, for each value that is not one, and what ``expect=`` says of it: a class or a type is the
#: model where its reader goes, so the refusal names the reader of it, and ``None`` names ``nothing``.
_NOT_EXPECTATIONS = pytest.mark.parametrize(
    ("value", "refusal"),
    [
        (None, "NoneType): pass expect=nothing for a response whose body is ignored"),
        (str, "the class str): for the body as text, use as_text"),
        (
            Order,
            "the class Order): write reader(Order) with a flavor's reader, from headgate.msgspec or headgate.pydantic",
        ),
        (
            list[Order],
            (
                "the type list[Order]): write reader(list[Order]) with a flavor's reader, from headgate.msgspec or "
                "headgate.pydantic"
            ),
        ),
        (_plain, "function)"),
        (lambda resp: resp, "function)"),
    ],
    ids=["none", "str", "class", "type", "function", "lambda"],
)


@_NOT_EXPECTATIONS
@pytest.mark.parametrize("verb", list(_CALLS))
async def test_every_call_refuses_a_non_reader_expect(verb: str, value: object, refusal: str) -> None:
    """Refuse a non-reader ``expect=`` where the call is made, before anything is sent, saying what to write."""
    fake = FakeTransport()
    async with Client(base_url="https://api.test", http=HttpOptions(transport=fake)) as client:
        with pytest.raises(TypeError) as caught:
            await _CALLS[verb](client, cast("Any", value))
    assert str(caught.value) == f"expect= takes a Reader or an Expect (got {refusal}"
    assert not fake.calls


@pytest.mark.parametrize("charset", ["base64", "rot13", "no-such-charset"])
def test_as_text_reads_a_charset_that_names_no_text_encoding_as_utf_8(charset: str) -> None:
    """Read UTF-8 where the ``charset`` decodes no text, as ``aiter_lines`` does, where ``response.text`` raises."""
    content_type = f"text/plain; charset={charset}"
    assert as_text(httpx2.Response(200, headers={"content-type": content_type}, content="naïve".encode())) == "naïve"


@pytest.mark.parametrize("content_type", ["text/plain", "text/plain; charset=utf-8", "text/plain; charset=latin-1"])
def test_as_text_strips_a_leading_byte_order_mark(content_type: str) -> None:
    """Drop a UTF-8 byte order mark and read the rest as UTF-8, which the mark says it is, whatever the charset."""
    body = b"\xef\xbb\xbf" + "naïve".encode()
    assert as_text(httpx2.Response(200, headers={"content-type": content_type}, content=body)) == "naïve"


async def test_as_text_reports_a_body_its_charset_cannot_decode() -> None:
    """Raise ``ResponseParseError`` for a UTF-16 body without a byte order mark, which UTF-16 cannot decode at all."""
    fake = FakeTransport().reply(
        "GET", "/x", httpx2.Response(200, headers={"content-type": "text/plain; charset=utf-16"}, content=b"h\x00i\x00")
    )
    async with Client(base_url="https://api.test", http=HttpOptions(transport=fake)) as client:
        with pytest.raises(ResponseParseError, match="utf-16"):
            await client.get("x", expect=as_text)
