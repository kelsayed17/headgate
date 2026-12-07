# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""A reader that cannot work fails where it is built, and a reader's own misuse is never blamed on the body.

``Reader(str)`` would return the response's ``repr``; a msgspec reader of a pydantic model or a plain class would
blame every good body on the server; a ``refuse=`` or ``response_check=`` that returns what is no refusal is the
caller's bug, not a body of the wrong shape.
"""

from __future__ import annotations

import enum
import functools
import gc
import io
import json
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final, NamedTuple, Self, TypedDict, cast, override

import httpx2
import msgspec
import pydantic
import pytest

import headgate
import headgate.msgspec
import headgate.pydantic
from headgate import Client, HttpOptions, Reader, UpstreamStatusError, body_reader, reader_for
from headgate._failures import is_reader_misuse, mint_error, reader_misuse
from headgate.errors import RefusedError, ResponseParseError
from headgate.msgspec import MsgspecCodec
from headgate.testing import FakeTransport, check_codec

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Coroutine, Mapping

    from typing_extensions import TypeForm

_BASE: Final = "https://api.example.test/"


class _Plain:
    """A class neither msgspec nor any codec knows how to build."""


class _Model(pydantic.BaseModel):
    """A pydantic model, which only the pydantic flavor decodes."""

    name: str


class _Row(msgspec.Struct, frozen=True):
    """A record of the msgspec codec's own kind."""

    value: int


class _Order(TypedDict):
    """A record typed as a dict, which a codec builds from its fields."""

    id: int


class _Point(NamedTuple):
    """A record typed as a tuple: called on a body's bytes, it holds them as its one field."""

    x: bytes


class _Symbol(str):
    """A text of one's own, which keeps ``str``'s constructor: called on a body's bytes, it holds their ``repr``."""

    __slots__ = ()


class _Rows(list[int]):
    """A list of one's own, which keeps ``list``'s constructor: called on a body's bytes, it holds their values."""


class _Tagged(str):
    """A text of one's own that adds an ``__init__`` and keeps ``str``'s ``__new__``, which reads the bytes."""

    __slots__ = ("source",)

    def __init__(self, value: object) -> None:
        """Record where the value came from."""
        del value
        self.source = "body"


class _Grown(list[int]):
    """A list of one's own that adds a ``__new__`` and keeps ``list``'s ``__init__``, which reads the bytes."""

    def __new__(cls, *args: object) -> Self:
        """Build the list empty, as ``list`` does."""
        del args
        return super().__new__(cls)


class _Ticker(str):
    """A text of one's own whose constructor decodes the bytes it is given, so it reads a body correctly."""

    __slots__ = ()

    def __new__(cls, content: bytes) -> Self:
        """Decode *content* as UTF-8."""
        return super().__new__(cls, content.decode())


class _Answer(bytes, enum.Enum):
    """An enum of bytes, which a body's bytes look up."""

    OK = b"OK"


@pytest.mark.parametrize(
    ("cls", "advice"),
    [
        (str, r"for the body as text, use as_text"),
        (bytes, r"for the body as bytes, use as_bytes"),
        (dict, r"for the body as JSON, use as_json"),
        (list, r"for the body as JSON, use as_json"),
        (int, r"for a class built from a response, write Reader\(lambda r: int\(r\)\)"),
        (_Plain, r"for a class built from a response, write Reader\(lambda r: _Plain\(r\)\)"),
    ],
    ids=["str", "bytes", "dict", "list", "int", "plain"],
)
def test_a_reader_refuses_a_class(cls: type, advice: str) -> None:
    """Refuse a class, whose call on the response is no reading of it, pointing to the reader it stands for."""
    with pytest.raises(
        TypeError, match=rf"^Reader takes a function of the response \(got the class {cls.__name__}\): {advice}$"
    ):
        Reader(cast("Callable[[httpx2.Response], object]", cls))


@pytest.mark.parametrize(
    ("decode", "got", "advice"),
    [
        (str, "the class str", r"for the body as text, use as_text"),
        (bytes, "the class bytes", r"for the body as bytes, use as_bytes"),
        (dict, "the class dict", r"for the body as JSON, use as_json"),
        (_Row, "the class _Row", r"write reader\(_Row\) with a flavor's reader, from headgate.msgspec or headgate"),
        (list[_Row], r"the type list\[_Row\]", r"write reader\(list\[_Row\]\) with a flavor's reader, from headgate"),
        (_Order, "the class _Order", r"write reader\(_Order\) with a flavor's reader"),
        (_Point, "the class _Point", r"write reader\(_Point\) with a flavor's reader"),
        (bool, "the class bool", r"write reader\(bool\) with a flavor's reader"),
        (tuple, "the class tuple", r"write reader\(tuple\) with a flavor's reader"),
        (set, "the class set", r"write reader\(set\) with a flavor's reader"),
        (frozenset, "the class frozenset", r"write reader\(frozenset\) with a flavor's reader"),
        (_Symbol, "the class _Symbol", r"write body_reader\(lambda content: _Symbol\(content\.decode\(\)\)\)$"),
        (_Rows, "the class _Rows", r"write body_reader\(lambda content: _Rows\(json\.loads\(content\)\)\)$"),
        (_Tagged, "the class _Tagged", r"write body_reader\(lambda content: _Tagged\(content\.decode\(\)\)\)$"),
        (_Grown, "the class _Grown", r"write body_reader\(lambda content: _Grown\(json\.loads\(content\)\)\)$"),
    ],
    ids=[
        "str",
        "bytes",
        "dict",
        "model",
        "type",
        "typed-dict",
        "named-tuple",
        "bool",
        "tuple",
        "set",
        "frozenset",
        "str-of-ones-own",
        "list-of-ones-own",
        "str-with-its-own-init",
        "list-with-its-own-new",
    ],
)
def test_a_body_reader_refuses_a_class(decode: object, got: str, advice: str) -> None:
    """Refuse a class or a type to decode the bytes with: ``str`` returned their ``repr``, a model held them.

    ``bool`` read every body but an empty one as ``True``, and ``tuple``, ``set`` and ``frozenset`` held its byte
    values, as a class of one's own that keeps the constructor of ``str`` or of ``list`` did.
    """
    with pytest.raises(
        TypeError, match=rf"^body_reader\(decode\) takes a function of the body's bytes \(got {got}\): {advice}"
    ):
        body_reader(cast("Callable[[bytes], object]", decode))


@pytest.mark.parametrize(
    ("decode", "content", "value"),
    [(int, b"42", 42), (_Answer, b"OK", _Answer.OK), (_Ticker, b"AAPL", "AAPL")],
    ids=["int", "enum-of-bytes", "str-that-decodes"],
)
def test_a_body_reader_takes_a_class_built_from_bytes(decode: type, content: bytes, value: object) -> None:
    """Accept a class a body's bytes build, as 0.12.1 did: only a class that misreads every body is refused.

    That is a builtin with a reader of its own or one that misreads every body, a class of one's own that keeps such
    a builtin's constructor, a model and a type expression.
    """
    read = body_reader(cast("Callable[[bytes], object]", decode))

    assert read(httpx2.Response(200, content=content)) == value


def test_a_body_reader_takes_bytes_io_for_a_zip_reader() -> None:
    """Accept ``io.BytesIO``, which holds the bytes as a file for a zip reader, as 0.12.1 did."""
    read = body_reader(io.BytesIO)

    assert read(httpx2.Response(200, content=b"PK")).getvalue() == b"PK"


def test_a_body_reader_of_bytes_with_a_check_is_told_to_hand_the_bytes_on() -> None:
    """Advise a function that hands the bytes on, for ``bytes`` with ``refuse=``: ``as_bytes`` takes no check."""
    with pytest.raises(TypeError, match=r"write body_reader\(lambda content: content, refuse=\.\.\.\) to check"):
        body_reader(cast("Callable[[bytes], bytes]", bytes), refuse=lambda _content: None)


def test_a_reader_takes_a_function_and_a_callable_object() -> None:
    """Accept a function and an instance with ``__call__``, which are functions of the response."""

    class Status:
        def __call__(self, response: httpx2.Response, /) -> int:
            return response.status_code

    assert repr(Reader(Status())) == "Reader(Status)"

    @Reader
    def status(response: httpx2.Response, /) -> int:
        return response.status_code

    assert repr(status) == "Reader(status)"


async def _read_later(response: httpx2.Response, /) -> int:
    """Return *response*'s status, written as a coroutine function, which a reader's caller never awaits."""
    return response.status_code


class _AwaitedRows:
    """An object whose call is a coroutine function, which a reader's caller never awaits."""

    async def __call__(self, response: httpx2.Response, /) -> int:
        """Return *response*'s status."""
        return response.status_code


async def _yield_later(response: httpx2.Response, /) -> AsyncIterator[int]:
    """Yield *response*'s status, written as an async generator function, which a reader's caller never iterates."""
    yield response.status_code


class _IteratedRows:
    """An object whose call is an async generator function, which a reader's caller never iterates."""

    async def __call__(self, response: httpx2.Response, /) -> AsyncIterator[int]:
        """Yield *response*'s status."""
        yield response.status_code


#: What a reader's caller calls and never awaits, written async, each with how a refusal names it.
_ASYNC_READS: Final = pytest.mark.parametrize(
    ("read", "got"),
    [
        (_read_later, "the coroutine function _read_later"),
        (functools.partial(_read_later), "the coroutine function _read_later"),
        (_AwaitedRows(), "_AwaitedRows, whose __call__ is a coroutine function"),
        (_yield_later, "the async generator function _yield_later"),
        (functools.partial(_yield_later), "the async generator function _yield_later"),
        (_IteratedRows(), "_IteratedRows, whose __call__ is an async generator function"),
    ],
    ids=["function", "partial", "callable-object", "generator", "generator-partial", "generator-object"],
)

#: Why a reader of any kind is refused for being async.
_SYNCHRONOUS: Final = (
    "readers are synchronous functions of the response, called once its body has arrived and never awaited: "
    "write def, not async def"
)


@pytest.mark.parametrize(
    ("build", "takes"),
    [
        (Reader, "Reader takes a function of the response"),
        (body_reader, "body_reader(decode) takes a function of the body's bytes"),
    ],
    ids=["reader", "body-reader"],
)
@_ASYNC_READS
def test_a_reader_refuses_an_async_function(build: Callable[[Any], object], takes: str, read: object, got: str) -> None:
    """Refuse an ``async def`` reader where it is given: called and never awaited, it returned a coroutine.

    One that yields, an async generator function, returned an async generator, which nothing iterated.
    """
    with pytest.raises(TypeError) as caught:
        build(read)
    assert str(caught.value) == f"{takes} (got {got}): {_SYNCHRONOUS}"


@pytest.mark.parametrize(
    "build",
    [
        lambda refuse: body_reader(lambda content: content, refuse=refuse),
        lambda refuse: reader_for(headgate.msgspec.CODEC, dict[str, int], refuse=refuse),
        lambda refuse: headgate.msgspec.reader(dict[str, int], refuse=refuse),
        lambda refuse: headgate.pydantic.reader(dict[str, int], refuse=refuse),
    ],
    ids=["body-reader", "reader-for", "msgspec", "pydantic"],
)
@_ASYNC_READS
def test_a_reader_refuses_an_async_refuse(build: Callable[[Any], object], read: object, got: str) -> None:
    """Refuse an ``async def`` ``refuse=`` where the reader is built, as its function is: it was never awaited.

    Its coroutine, which is no ``RefusedError``, failed the first call that read a body.
    """
    with pytest.raises(TypeError) as caught:
        build(read)
    assert str(caught.value) == (
        f"refuse= takes a function of the decoded value, returning a RefusedError or None to accept it (got {got}): "
        f"{_SYNCHRONOUS}"
    )


async def _decode_later(content: bytes, /) -> bytes:
    """Return *content*, written as a coroutine function, which a reader's caller never awaits."""
    return content


def _reads_on(response: httpx2.Response, /) -> Coroutine[object, object, int]:
    """Return what :func:`_read_later` returns for *response*: a ``def`` that hands on an ``async def``'s coroutine."""
    return _read_later(response)


def _decodes_on(content: bytes, /) -> Coroutine[object, object, bytes]:
    """Return what :func:`_decode_later` returns for *content*, unawaited, as :func:`_reads_on` does."""
    return _decode_later(content)


class _DecodesLater(MsgspecCodec):
    """A codec whose decoder is a plain function that returns a coroutine: it hands each body to an ``async def``."""

    @override
    def decoder[T](self, type_: TypeForm[T], /) -> Callable[[bytes], T]:
        return lambda content: cast("T", _decode_later(content))


def _reads_the_error(value: object) -> RefusedError | None:
    """Refuse a value whose ``error`` is set, subscripting what it is given, as a check of an envelope does."""
    return RefusedError("refused") if cast("Mapping[str, object]", value)["error"] else None


@pytest.mark.filterwarnings("error")
@pytest.mark.parametrize(
    "read",
    [
        Reader(_reads_on),
        body_reader(_decodes_on),
        reader_for(_DecodesLater(), int),
        body_reader(_decodes_on, refuse=_reads_the_error),
        reader_for(_DecodesLater(), dict[str, object], refuse=_reads_the_error),
    ],
    ids=["reader", "body-reader", "codec", "body-reader-with-refuse", "codec-with-refuse"],
)
async def test_a_reader_that_returns_a_coroutine_is_refused_at_the_call(read: Reader[object]) -> None:
    """Refuse a reader whose function returns a coroutine, closing it unrun, as the caller's bug, not the body's.

    A ``def`` that returns what an ``async def`` it calls returns handed the call a coroutine in place of its value,
    and Python warned that it was never awaited. A decode's coroutine is refused before ``refuse=`` sees it: the check
    read it as the value, and the call failed as the server's unreadable body (``'coroutine' object is not
    subscriptable``).
    """
    async with _client(httpx2.Response(200, content=b"1")) as client:
        with pytest.raises(TypeError) as raised:
            await client.get("x", expect=read)
    assert str(raised.value) == f"{read!r} is async (it returned a coroutine): {_SYNCHRONOUS}"
    assert is_reader_misuse(raised.value), "raised as it is, never as the server's unreadable body"
    gc.collect()


def _with_a_table(response: httpx2.Response, table: str) -> str:
    """Return *table*: a function of the response and of a table, which a reader cannot call."""
    del response
    return table


def _with_a_keyword(response: httpx2.Response, *, table: str) -> str:
    """Return *table*: a function of the response and of a keyword it requires, which a reader cannot call."""
    del response
    return table


@pytest.mark.parametrize(
    ("read", "got"),
    [
        (lambda: 1, "<lambda>: too many positional arguments"),
        (_with_a_table, "_with_a_table: missing a required argument: 'table'"),
        (_with_a_keyword, "_with_a_keyword: missing a required keyword-only argument: 'table'"),
    ],
    ids=["no-argument", "two-arguments", "required-keyword"],
)
def test_a_reader_refuses_a_function_the_response_alone_cannot_call(read: object, got: str) -> None:
    """Refuse a function that cannot be called with the response alone: every body failed as the server's."""
    with pytest.raises(TypeError) as caught:
        Reader(cast("Callable[[httpx2.Response], object]", read))
    assert str(caught.value) == f"Reader takes a function of the response, called with the response alone (got {got})"


def _with_a_table_of(content: bytes, table: str) -> bytes:
    """Return *content*: a function of the bytes and of a table it requires, which a reader cannot pass."""
    del table
    return content


class _Parsed:
    """A value built from a body's bytes and a flag it requires, which a reader cannot pass."""

    def __init__(self, content: bytes, *, strict: bool) -> None:
        """Hold *content*, read strictly or not."""
        self.content = content
        self.strict = strict


#: What a refusal says of a body reader's decode, and of a reader's refuse=, that one value alone cannot be passed to.
_BYTES_ALONE: Final = "body_reader(decode) takes a function of the body's bytes, called with the bytes alone"
_VALUE_ALONE: Final = (
    "refuse= takes a function of the decoded value, returning a RefusedError or None to accept it, called with the "
    "decoded value alone (got <lambda>: too many positional arguments)"
)


@pytest.mark.parametrize(
    ("build", "says"),
    [
        (lambda: body_reader(cast("Any", lambda: 1)), f"{_BYTES_ALONE} (got <lambda>: too many positional arguments)"),
        (
            lambda: body_reader(cast("Any", _with_a_table_of)),
            f"{_BYTES_ALONE} (got _with_a_table_of: missing a required argument: 'table')",
        ),
        (
            lambda: body_reader(cast("Any", _Parsed)),
            f"{_BYTES_ALONE} (got _Parsed: missing a required keyword-only argument: 'strict')",
        ),
        (lambda: body_reader(bytes.strip, refuse=cast("Any", lambda: None)), _VALUE_ALONE),
        (lambda: reader_for(headgate.msgspec.CODEC, dict[str, int], refuse=cast("Any", lambda: None)), _VALUE_ALONE),
        (lambda: headgate.msgspec.reader(dict[str, int], refuse=cast("Any", lambda: None)), _VALUE_ALONE),
        (lambda: headgate.pydantic.reader(dict[str, int], refuse=cast("Any", lambda: None)), _VALUE_ALONE),
    ],
    ids=["decode-no-argument", "decode-two-arguments", "decode-class", "refuse", "reader-for", "msgspec", "pydantic"],
)
def test_a_body_readers_functions_are_refused_when_their_one_value_cannot_be_passed(
    build: Callable[[], object], says: str
) -> None:
    """Refuse a decode the body's bytes alone, or a ``refuse=`` the decoded value alone, cannot be passed to.

    Each was taken, and every call failed as the server's unreadable body (``takes 0 positional arguments but 1 was
    given``), as ``Reader``'s own function did.
    """
    with pytest.raises(TypeError) as caught:
        build()
    assert str(caught.value) == says


def _with_settings[V, R](function: Callable[[V, dict[str, bool]], R]) -> Callable[[V], R]:
    """Decorate *function*, a function of one value and of settings, supplying the settings, as a decorator may."""

    @functools.wraps(function)
    def supplied(value: V, /) -> R:
        return function(value, {"strict": True})

    return supplied


@_with_settings
def _read_with(response: httpx2.Response, settings: dict[str, bool]) -> int:
    """Return *response*'s status, given the settings its decorator supplies."""
    del settings
    return response.status_code


@_with_settings
def _decode_with(content: bytes, settings: dict[str, bool]) -> bytes:
    """Return *content*, given the settings its decorator supplies."""
    del settings
    return content


@_with_settings
def _refuse_with(value: object, settings: dict[str, bool]) -> RefusedError | None:
    """Accept *value*, given the settings its decorator supplies."""
    del value, settings


def test_a_decorated_function_is_judged_as_the_wrapper_it_is_called_through() -> None:
    """Take a ``functools.wraps`` wrapper that supplies what the function it wraps takes besides, as 0.15.0 read it.

    ``inspect.signature`` follows ``__wrapped__`` to the wrapped function, which takes a second argument, and that
    refused it; the reader calls the wrapper, which takes the one value alone.
    """
    response = httpx2.Response(200, content=b"x")

    assert Reader(_read_with)(response) == httpx2.codes.OK
    assert body_reader(_decode_with, refuse=_refuse_with)(response) == b"x"


@pytest.mark.parametrize(
    "decode",
    [lambda content, strict=True: (content, strict), functools.partial(_with_a_table_of, table="t"), max],
    ids=["optional-argument", "partial", "no-signature"],
)
def test_a_body_reader_takes_a_function_the_bytes_alone_can_be_passed_to(decode: Callable[[bytes], object]) -> None:
    """Accept a decode the body's bytes alone can be passed to, and one whose signature Python cannot read."""
    response = httpx2.Response(200, content=b"ab")

    assert body_reader(decode)(response) == decode(b"ab")


@pytest.mark.parametrize(
    "read",
    [
        lambda *args: args,
        lambda response, extra=None: (response, extra),
        functools.partial(_with_a_table, table="t"),
        vars,
    ],
    ids=["any-arguments", "optional-argument", "partial", "no-signature"],
)
def test_a_reader_takes_a_function_the_response_alone_can_call(read: Callable[[httpx2.Response], object]) -> None:
    """Accept any function the response alone can be passed to, and one whose signature Python cannot read.

    ``vars`` is a builtin with no signature to read: calling it checks its arguments, and the response is one.
    """
    response = httpx2.Response(200)

    assert Reader(read)(response) == read(response)


@pytest.mark.parametrize(
    "read", [headgate.as_json, headgate.msgspec.reader(dict[str, int])], ids=["as-json", "codec-reader"]
)
def test_a_body_reader_refuses_a_reader(read: Reader[object]) -> None:
    """Refuse a ``Reader`` where a function of the body's bytes goes: it read the bytes as a response, and failed."""
    with pytest.raises(TypeError) as caught:
        body_reader(cast("Callable[[bytes], object]", read))
    assert str(caught.value) == (
        f"body_reader(decode) takes a function of the body's bytes (got {read!r}, a reader of the whole response): "
        "pass it as expect= itself"
    )


def test_the_msgspec_flavor_refuses_a_pydantic_model() -> None:
    """Refuse a pydantic model where the reader is built, naming the flavor that decodes it."""
    with pytest.raises(
        TypeError,
        match=r"^headgate\.msgspec cannot decode _Model, a pydantic model: use headgate\.pydantic\.reader\(_Model\)",
    ):
        headgate.msgspec.reader(_Model)


@pytest.mark.parametrize(
    "type_", [_Plain, list[_Plain], dict[str, _Plain] | None], ids=["class", "list", "optional-dict"]
)
def test_the_msgspec_flavor_refuses_a_class_it_does_not_know(type_: TypeForm[object]) -> None:
    """Refuse a plain class, anywhere in the type, where the reader is built, naming it and what msgspec decodes."""
    with pytest.raises(TypeError, match=r"^headgate\.msgspec cannot decode _Plain, a class msgspec does not know: "):
        headgate.msgspec.reader(type_)


def test_the_msgspec_flavor_decodes_object_as_any_value() -> None:
    """Accept ``object``, which msgspec decodes as any JSON value."""
    assert headgate.msgspec.decode(b"[1]", object) == [1]


@pytest.mark.parametrize(
    ("type_", "name"), [(_Plain, "_Plain"), (list[_Plain], "_Plain"), (_Row, "_Row")], ids=["class", "list", "struct"]
)
def test_the_pydantic_flavor_refuses_a_class_it_has_no_schema_for(type_: TypeForm[object], name: str) -> None:
    """Refuse a class pydantic has no schema for with ``TypeError``, as the msgspec flavor does, naming the class."""
    with pytest.raises(TypeError, match=rf"^headgate\.pydantic cannot decode {name}, a class pydantic has no schema "):
        headgate.pydantic.reader(type_)


@pytest.mark.parametrize(
    ("type_", "message"),
    [
        (_Plain, r"^headgate\.msgspec cannot encode _Plain, a class msgspec does not know: "),
        (list[_Plain], r"^headgate\.msgspec cannot encode _Plain, a class msgspec does not know: "),
        (
            _Model,
            r"^headgate\.msgspec cannot encode _Model, a pydantic model: use headgate\.pydantic\.writer\(_Model\)",
        ),
    ],
    ids=["class", "list", "model"],
)
def test_the_msgspec_flavor_refuses_a_writer_of_a_class_it_does_not_know(type_: TypeForm[object], message: str) -> None:
    """Refuse a writer of a class msgspec cannot encode where it is built, as its reader is refused."""
    with pytest.raises(TypeError, match=message):
        headgate.msgspec.writer(type_)


@pytest.mark.parametrize(("type_", "name"), [(_Plain, "_Plain"), (list[_Plain], "_Plain")], ids=["class", "list"])
def test_the_pydantic_flavor_refuses_a_writer_of_a_class_it_has_no_schema_for(
    type_: TypeForm[object], name: str
) -> None:
    """Say ``encode`` for a writer, and point a msgspec struct to the msgspec flavor's writer."""
    message = rf"^headgate\.pydantic cannot encode {name}, a class pydantic has no schema for: "
    with pytest.raises(TypeError, match=message + r".*headgate\.msgspec\.writer"):
        headgate.pydantic.writer(type_)


def test_the_pydantic_flavor_names_the_class_it_was_given() -> None:
    """Name the class given, not pydantic's spelling of it, when the type is one class."""
    with pytest.raises(TypeError, match=r"^headgate\.pydantic cannot decode _Row, "):
        headgate.pydantic.reader(_Row)


class _TrustsEveryClass(MsgspecCodec):
    """A codec whose decoder builds for any class, and fails only at the first body."""

    @override
    def decoder[T](self, type_: TypeForm[T], /) -> Callable[[bytes], T]:
        return cast("Callable[[bytes], T]", msgspec.json.Decoder(type_).decode)


def test_the_conformance_check_asks_a_codec_to_refuse_an_unknown_class() -> None:
    """Fail a codec that builds a decoder for a class it cannot decode, which would blame every body on the server."""
    with pytest.raises(AssertionError, match=r"^_TrustsEveryClass built a decoder for a class it cannot decode"):
        check_codec(_TrustsEveryClass(), record=_Row)


def _client(*replies: httpx2.Response) -> Client:
    return Client(base_url=_BASE, http=HttpOptions(transport=FakeTransport().reply("GET", "/x", *replies)))


async def test_a_refuse_that_returns_no_refusal_is_the_callers_bug() -> None:
    """Raise ``TypeError`` naming ``refuse=`` for a check that returns a string, not ``ResponseParseError``."""
    read = body_reader(
        lambda body: body, refuse=cast("Callable[[bytes], RefusedError | None]", lambda body: body.decode())
    )
    async with _client(httpx2.Response(200, content=b"x")) as client:
        with pytest.raises(
            TypeError, match=r"^refuse= returns a RefusedError, or None to accept the value \(got str\)"
        ) as raised:
            await client.get("x", expect=read)
    assert type(raised.value) is TypeError, "no private class reaches the caller"


async def test_a_refuse_that_returns_a_class_names_it() -> None:
    """Name a class a check returned, as the class it is."""

    def returns_the_class(body: bytes) -> object:
        del body
        return RefusedError

    read = body_reader(lambda body: body, refuse=cast("Callable[[bytes], RefusedError | None]", returns_the_class))
    async with _client(httpx2.Response(200, content=b"x")) as client:
        with pytest.raises(TypeError, match=r"\(got the class RefusedError\)$"):
            await client.get("x", expect=read)


async def _refuses_later(value: object, /) -> RefusedError | None:
    """Refuse nothing, later: an ``async def`` check, whose coroutine a plain ``refuse=`` hands on."""
    del value
    return None


def _hands_on_a_coroutine(value: object, /) -> Coroutine[object, object, RefusedError | None]:
    """Return what :func:`_refuses_later` returns, unawaited, as a plain ``def`` that calls an ``async def`` does."""
    return _refuses_later(value)


@pytest.mark.filterwarnings("error")
async def test_a_refuse_that_returns_a_coroutine_closes_it_unrun() -> None:
    """Close the coroutine a plain ``refuse=`` returns when the call refuses it: nothing awaits it.

    It was refused, and left open, so Python still warned that it was never awaited.
    """
    read = body_reader(lambda body: body, refuse=cast("Callable[[bytes], RefusedError | None]", _hands_on_a_coroutine))
    async with _client(httpx2.Response(200, content=b"x")) as client:
        with pytest.raises(
            TypeError, match=r"^refuse= returns a RefusedError, or None to accept the value \(got coroutine\)$"
        ):
            await client.get("x", expect=read)
    gc.collect()


def test_a_refusal_is_raised_as_an_upstream_status_error() -> None:
    """Refuse a ``kind`` that is no ``UpstreamStatusError``, which the client could not raise the refusal as."""
    with pytest.raises(
        TypeError,
        match=r"^kind= takes the UpstreamStatusError subclass .* \(got the class ValueError\): write kind=AuthError ",
    ):
        RefusedError("no", kind=cast("Any", ValueError))
    with pytest.raises(TypeError, match=r"^kind= takes the UpstreamStatusError subclass .* \(got str\): write "):
        RefusedError("no", kind=cast("Any", "auth"))
    assert RefusedError("no", kind=UpstreamStatusError).kind is UpstreamStatusError


@pytest.mark.parametrize("code", [4.2, True, b"Q"], ids=["float", "bool", "bytes"])
def test_a_refusals_code_is_text_or_a_number(code: object) -> None:
    """Refuse a ``code`` that is neither a ``str``, an ``int`` nor ``None``, which no provider's code is."""
    with pytest.raises(
        TypeError,
        match=rf"^code= takes the provider's own code, a str or an int, or None for none \(got {type(code).__name__}\)",
    ):
        RefusedError("no", code=cast("Any", code))
    assert RefusedError("no", code="").code == ""


def test_a_refusals_numeric_code_is_kept_as_its_text() -> None:
    """Keep an ``int`` code, read from a JSON body, as its text, the ``str`` the error it becomes carries."""
    assert RefusedError("no", code=42).code == "42"
    assert RefusedError("no", code=HTTPStatus.NOT_FOUND).code == "404"
    assert repr(RefusedError("no", code=42)) == "RefusedError('no', code='42', kind=UpstreamStatusError)"


async def test_a_numeric_code_from_a_body_is_a_handled_refusal() -> None:
    """Raise a refusal whose code a ``refuse=`` hook read from the body as a number as the status error, code as text.

    ``RefusedError("bad", code=body["code"])`` over ``{"code": 42}`` raised a bare ``TypeError`` out of the call, past
    ``except ClientError``, where 0.17.0 raised ``UpstreamStatusError`` with ``code=42``.
    """

    def refuse(body: bytes) -> RefusedError:
        return RefusedError("bad", code=json.loads(body)["code"])

    read = body_reader(lambda body: body, refuse=refuse)
    async with _client(httpx2.Response(200, content=b'{"code": 42}')) as client:
        with pytest.raises(UpstreamStatusError) as raised:
            await client.get("x", expect=read)
    assert raised.value.code == "42"


@pytest.mark.parametrize("built", [{"kind": ValueError}, {"code": 4.2}], ids=["kind-of-another-class", "code-not-text"])
async def test_a_refusal_built_wrong_in_a_refuse_hook_is_the_callers_bug(built: dict[str, object]) -> None:
    """Raise the ``TypeError`` a ``RefusedError`` built wrong raises in ``refuse=`` as it is, not as the body's."""

    def refuse(body: bytes) -> RefusedError:
        del body
        return RefusedError("no", **cast("Any", built))

    read = body_reader(lambda body: body, refuse=refuse)
    async with _client(httpx2.Response(200, content=b"x")) as client:
        with pytest.raises(TypeError, match=r"^(kind|code)= takes ") as raised:
            await client.get("x", expect=read)
    assert is_reader_misuse(raised.value)


async def test_a_response_check_that_returns_no_refusal_is_the_callers_bug() -> None:
    """Raise ``TypeError`` naming ``response_check=`` for a check that returns a string."""
    fake = FakeTransport().reply("GET", "/x", 200)
    check = cast("Callable[[httpx2.Response], RefusedError | None]", lambda response: response.reason_phrase)
    http = HttpOptions(transport=fake, response_check=check, follow_redirects=False)
    async with Client(base_url=_BASE, http=http) as client:
        with pytest.raises(TypeError, match=r"^response_check= returns a RefusedError, or None to accept the response"):
            await client.get("x", expect=headgate.as_bytes)


def test_a_token_mint_raises_a_readers_misuse_as_it_is() -> None:
    """Leave a reader's misuse in a token mint unmapped, where any other ``TypeError`` reads as an unreadable token."""
    misuse = reader_misuse("refuse= returns a RefusedError, or None to accept the value (got str)")

    assert mint_error(misuse, source="tokens") is misuse
    assert isinstance(mint_error(TypeError("shape"), source="tokens"), ResponseParseError)
