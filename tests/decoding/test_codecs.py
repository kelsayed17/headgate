# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""``Codec``: the interface to a serialization library, the readers and writers built on one, and its conformance check.

The core imports no serialization library. These tests drive it with codecs of their own, built on msgspec but
changed in one way each, so that what the core does with a codec, and what ``check_codec`` refuses, is pinned
independently of any one library.
"""

from __future__ import annotations

import gc
import importlib
import json
import re
import sys
import traceback
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Final, Literal, Optional, cast, override

import httpx2
import msgspec
import pytest
from pydantic import BaseModel, field_serializer
from pydantic_core import PydanticSerializationError

from headgate import Client, Codec, EncodedBody, HttpOptions, decode_with, nothing, reader_for, writer_for
from headgate import msgspec as msgspec_flavor
from headgate import pydantic as pydantic_flavor
from headgate._core import type_text
from headgate._failures import MESSAGE_TEXT_LIMIT, is_reader_misuse
from headgate.errors import DecodeError, ResponseParseError
from headgate.msgspec import MsgspecCodec
from headgate.testing import FakeTransport, check_codec
from tests.support.responses import response

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from types import ModuleType

    from typing_extensions import TypeForm


class _Row(msgspec.Struct, frozen=True):
    """A record with one field, of msgspec's kind."""

    value: int


class _Model(BaseModel):
    """A record with one field, of pydantic's kind."""

    value: int


class _ShapeError(Exception):
    """A library's own error for a body of the wrong shape: no ``ValueError``, so nothing but the codec names it."""


class _Tagged(MsgspecCodec):
    """JSON under a media type of its own, raising its own error type: a codec that is not one of headgate's."""

    media_type: ClassVar[str] = "application/vnd.example+json"
    errors: ClassVar[tuple[type[Exception], ...]] = (_ShapeError,)

    @override
    def decoder[T](self, type_: TypeForm[T], /) -> Callable[[bytes], T]:
        decode = super().decoder(type_)

        def _decode(content: bytes) -> T:
            try:
                return decode(content)
            except msgspec.DecodeError as exc:
                raise _ShapeError(str(exc)) from exc

        return _decode

    @override
    def describe(self, error: Exception, /) -> str:
        return f"shape: {error}"


_TAGGED = _Tagged()


# --- The built-in codecs keep the promises ---


@pytest.mark.parametrize(
    ("codec", "record"),
    [(msgspec_flavor.CODEC, _Row), (pydantic_flavor.CODEC, _Model)],
    ids=["msgspec", "pydantic"],
)
@pytest.mark.filterwarnings("error")
def test_the_built_in_codecs_pass_the_conformance_check(codec: Codec, record: type) -> None:
    """Keep every promise: a media type, a round trip, strict types, malformed bytes refused, quiet messages.

    Warnings are errors: pydantic warns, quoting the value, when it serializes by an adapter of another type.
    """
    check_codec(codec, record=record)


# --- Readers and writers on any codec ---


async def test_a_writer_sends_its_codecs_media_type() -> None:
    """Send the codec's bytes under the codec's media type."""
    fake = FakeTransport().reply("POST", "/rows", 201)
    client = Client(base_url="https://api.test", http=HttpOptions(transport=fake))
    await client.post("rows", body=writer_for(_TAGGED, _Row)(_Row(value=1)), expect=nothing)

    assert fake.calls[0].headers["content-type"] == "application/vnd.example+json"
    assert fake.calls[0].content == b'{"value":1}'


async def test_a_codecs_own_error_is_a_parse_error_with_its_description() -> None:
    """Raise a library's own error as ``ResponseParseError``, described by the codec, never escaping the tree."""
    fake = FakeTransport().reply("GET", "/rows", httpx2.Response(200, json={"value": "one"}))
    client = Client(base_url="https://api.test", http=HttpOptions(transport=fake))

    with pytest.raises(ResponseParseError, match=r"shape: Expected `int`, got `str` - at `\$\.value`") as raised:
        await client.get("rows", expect=reader_for(_TAGGED, _Row))
    assert raised.value.__cause__ is None


def test_an_empty_body_reads_as_the_codecs_empty_array() -> None:
    """Read an empty body as the empty array the codec encodes, when the reader allows it."""
    assert reader_for(_TAGGED, list[_Row], allow_empty_body=True)(response(b"")) == []


@pytest.mark.parametrize(
    "codec", [_TAGGED, msgspec_flavor.CODEC, pydantic_flavor.CODEC], ids=["own", "msgspec", "pydantic"]
)
@pytest.mark.parametrize("body", [b"", b" \r\n"], ids=["empty", "blank"])
def test_an_empty_body_is_refused_unless_the_reader_allows_it(codec: Codec, body: bytes) -> None:
    """Refuse an empty body by default, saying it is empty and which option reads one, not the parser's words.

    An empty 200 is corruption for every provider but a list-shaped one.
    """
    with pytest.raises(DecodeError, match=r"^the body is empty: allow_empty_body=True reads one as an empty list$"):
        reader_for(codec, list[int])(response(body))


def _decode_with_msgspec[T](content: bytes | str, type_: type[T]) -> T:
    """Decode *content* with ``decode_with`` on the msgspec codec."""
    return decode_with(msgspec_flavor.CODEC, content, type_)


#: Each decode of content that is not a whole response: both flavors' ``decode``, and ``decode_with``.
_DECODES: Final = [msgspec_flavor.decode, pydantic_flavor.decode, _decode_with_msgspec]


@pytest.mark.parametrize("decode", _DECODES, ids=["msgspec", "pydantic", "decode-with"])
def test_a_decode_reads_text_as_its_utf8_bytes(decode: Callable[[bytes | str, type[object]], object]) -> None:
    """Read a ``str``, such as a server-sent event's data, as the bytes it is in UTF-8, as it reads those bytes."""
    assert decode('{"name": "na\u00efve"}', dict[str, str]) == {"name": "naïve"}
    assert decode('{"name": "naïve"}', dict[str, str]) == decode('{"name": "naïve"}'.encode(), dict[str, str])


@pytest.mark.parametrize("decode", _DECODES, ids=["msgspec", "pydantic", "decode-with"])
@pytest.mark.parametrize(
    ("content", "got"), [(bytearray(b"{}"), "bytearray"), (memoryview(b"{}"), "memoryview"), (None, "NoneType")]
)
def test_a_decode_refuses_content_that_is_neither_bytes_nor_text(
    decode: Callable[[object, type[object]], object], content: object, got: str
) -> None:
    """Refuse anything but ``bytes`` and a ``str``, naming both, rather than read a buffer as a library would."""
    message = rf"^content= takes bytes or a str, such as a response's content or an event's data \(got {got}\)$"
    with pytest.raises(TypeError, match=message):
        decode(content, dict[str, int])


@pytest.mark.parametrize("decode", _DECODES, ids=["msgspec", "pydantic", "decode-with"])
def test_a_decode_refuses_text_no_utf8_can_carry(decode: Callable[[str, type[object]], object]) -> None:
    """Refuse a ``str`` holding a lone surrogate, which no UTF-8 holds, as content that is not JSON, keeping it out."""
    with pytest.raises(DecodeError, match=r"^not UTF-8 text: it holds a lone surrogate$"):
        decode('"\ud800"', str)


@pytest.mark.parametrize("decode", _DECODES, ids=["msgspec", "pydantic", "decode-with"])
def test_a_decode_refuses_bytes_that_are_not_utf8(decode: Callable[[bytes, type[object]], object]) -> None:
    """Refuse a JSON string whose bytes are not UTF-8 with a ``DecodeError`` in every flavor, not a bare error.

    msgspec counts the bad byte within the string, not the body, so its refusal names no byte.
    """
    message = r"^not UTF-8 text: a JSON string holds bytes that are not UTF-8$|Invalid JSON: invalid unicode code point"
    with pytest.raises(DecodeError, match=message):
        decode(b'"\xff"', str)


#: Every function that takes a codec, called with one.
_EACH_CODEC_TAKER: Final = pytest.mark.parametrize(
    "build",
    [
        lambda codec: decode_with(codec, b"1", int),
        lambda codec: reader_for(codec, int),
        lambda codec: writer_for(codec, int),
        check_codec,
    ],
    ids=["decode-with", "reader-for", "writer-for", "check-codec"],
)


@_EACH_CODEC_TAKER
def test_a_codecs_class_is_refused_where_a_codec_goes(build: Callable[[Any], object]) -> None:
    """Refuse a codec's class, which has a codec's members as functions, saying to pass an instance."""
    message = (
        r"^codec= takes a Codec, such as headgate\.msgspec\.CODEC \(got the class MsgspecCodec\): pass an instance, "
        r"such as MsgspecCodec\(\)$"
    )
    with pytest.raises(TypeError, match=message):
        build(MsgspecCodec)


@_EACH_CODEC_TAKER
@pytest.mark.parametrize(
    ("errors", "got"),
    [
        ([msgspec.DecodeError], "list"),
        (int, "the class int"),
        ("DecodeError", "str"),
        ((msgspec.DecodeError, "ValidationError"), "str among them"),
        ((msgspec.DecodeError, int), "the class int among them"),
    ],
    ids=["list", "class", "name", "name-among-them", "class-among-them"],
)
def test_a_codec_whose_errors_except_cannot_take_is_refused_where_a_codec_goes(
    build: Callable[[Any], object], errors: object, got: str
) -> None:
    """Refuse ``errors`` that ``except`` does not take, a list or anything but exception classes, naming the codec.

    A reader catches them with ``except``: a list read every valid body, and blamed a malformed one on the server, as
    an unreadable body whose message was Python's complaint about the ``except`` clause.
    """
    codec = type("_Listed", (MsgspecCodec,), {"errors": errors})()
    message = (
        r"^_Listed\.errors takes an exception class, or a tuple of them, such as \(ValueError, KeyError\) "
        rf"\(got {got}\)$"
    )
    with pytest.raises(TypeError, match=message):
        build(codec)


def test_a_codec_whose_errors_is_one_exception_class_reads_and_refuses_as_one_with_a_tuple() -> None:
    """Take a lone exception class as ``errors``, as ``except`` takes one, and as 0.13.4 did.

    A valid body reads, a malformed one is a ``DecodeError``, and the codec keeps every promise ``check_codec`` asks.
    """
    # The protocol types errors as a tuple, though a reader takes one class as except does.
    codec = cast("Any", type("_Lone", (MsgspecCodec,), {"errors": msgspec.DecodeError})())

    assert decode_with(codec, b'{"a": 1}', dict[str, int]) == {"a": 1}
    assert reader_for(codec, dict[str, int])(response(b'{"a": 1}')) == {"a": 1}
    with pytest.raises(DecodeError):
        decode_with(codec, b"{oops", dict[str, int])
    check_codec(codec, record=_Row)


@pytest.mark.filterwarnings("error")
def test_readers_and_writers_hand_a_codec_the_type_they_were_built_for() -> None:
    """Build the empty array and each writer from the declared types, which pydantic serializes by without a warning."""
    codec = pydantic_flavor.CODEC
    assert reader_for(codec, list[_Model], allow_empty_body=True)(response(b"")) == []
    assert writer_for(codec, _Model)(_Model(value=1)) == EncodedBody(b'{"value":1}', "application/json")
    assert pydantic_flavor.writer(_Model)(_Model(value=1)).content == b'{"value":1}'


def test_a_hand_written_writer_returns_an_encoded_body_sent_as_json() -> None:
    """Send what a plain function writes as JSON by default, for a writer that is not built on a codec."""

    def write(value: dict[str, int], /) -> EncodedBody:
        return EncodedBody(json.dumps(value).encode())

    assert write({"a": 1}) == EncodedBody(b'{"a": 1}', "application/json")


def test_a_description_is_bounded() -> None:
    """Cut a long description to the bound every decode message keeps."""

    class _Wordy(_Tagged):
        @override
        def describe(self, error: Exception, /) -> str:
            return "x" * 5000

    with pytest.raises(DecodeError) as raised:
        decode_with(_Wordy(), b"{", _Row)
    assert len(str(raised.value)) <= MESSAGE_TEXT_LIMIT


@pytest.mark.parametrize(
    ("codec", "record"),
    [(msgspec_flavor.CODEC, _Row), (pydantic_flavor.CODEC, _Model)],
    ids=["msgspec", "pydantic"],
)
def test_a_refusal_does_not_chain_the_library_error_that_quotes_the_input(codec: Codec, record: type) -> None:
    """Raise the description alone: a chained library error repeats the input to any traceback or ``logger.exception``.

    msgspec quotes an enum value it refuses, and pydantic its input, either of which may be a credential. The value is
    named, not written in the call, since a traceback quotes the line that raised.
    """
    planted = "sk-planted"
    with pytest.raises(DecodeError) as raised:
        decode_with(codec, json.dumps({"value": planted}).encode(), record)
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__
    assert planted not in "".join(traceback.format_exception(raised.value))


# --- A codec member that breaks the protocol is named, never blamed on a body or an option ---


def _breaking(name: str, **members: object) -> Codec:
    """Return msgspec's codec as a class *name* of one's own, whose *members* replace msgspec's as written."""
    return cast("Codec", type(name, (MsgspecCodec,), members)())


async def _builds_later(self: object, type_: object, /) -> Callable[[bytes], object]:
    """Build a codec's function later, as an ``async def`` ``decoder`` or ``encoder`` does: its call is a coroutine."""
    del self, type_
    return json.loads


def _builds_nothing(self: object, type_: object, /) -> None:
    """Build no function, as a ``decoder`` or ``encoder`` that forgot its ``return`` does."""
    del self, type_


async def _runs_later(value: object, /) -> object:
    """Return *value*, as an ``async def`` function a codec builds does, which no reader or writer awaits."""
    return value


def _builds_an_async_function(self: object, type_: object, /) -> Callable[[object], Awaitable[object]]:
    """Build an ``async def`` function, as a ``decoder`` or ``encoder`` of an async library might."""
    del self, type_
    return _runs_later


def _builds_a_class(self: object, type_: object, /) -> type:
    """Return a model class where a function goes: calling it builds an instance from its fields, not from bytes."""
    del self, type_
    return _Row


@dataclass(frozen=True)
class _Boxed[T]:
    """A generic model, which takes its one field, of any type."""

    value: T


def _builds_a_parametrized_model(self: object, type_: object, /) -> object:
    """Return a parametrized model where a function goes, as a decoder of a generic model asked for one returns it."""
    del self, type_
    return _Boxed[int]


def _builds_its_type(self: object, type_: object, /) -> object:
    """Return the type it was asked for, as a function of the body's bytes: ``int(b"42")`` is ``42``."""
    del self
    return type_


#: What a refusal of a model class in a function's place says to write.
_NOT_THE_TYPE: Final = "return the function the library builds for the type, not the type itself"


#: Why a codec's member, or a function it builds, is refused for being async.
_MEMBERS_SYNCHRONOUS: Final = (
    "a codec's members, and the functions they build, are synchronous functions, which readers and writers call "
    "without awaiting: write def, not async def"
)

#: What a codec's ``decoder`` and ``encoder`` return, as a refusal words it.
_DECODES: Final = "a function of the body's bytes"
_ENCODES: Final = "a function writing a value as bytes"


@pytest.mark.filterwarnings("error")
@pytest.mark.parametrize(
    "build",
    [
        lambda codec: reader_for(codec, dict[str, int]),
        lambda codec: decode_with(codec, b'{"a": 1}', dict[str, int]),
        check_codec,
    ],
    ids=["reader-for", "decode-with", "check-codec"],
)
@pytest.mark.parametrize(
    ("decoder", "says"),
    [
        (_builds_later, f"is async (it returned a coroutine): {_MEMBERS_SYNCHRONOUS}"),
        (_builds_nothing, f"returns {_DECODES} (got NoneType)"),
        (
            _builds_an_async_function,
            f"returns {_DECODES} (got the coroutine function _runs_later): {_MEMBERS_SYNCHRONOUS}",
        ),
        (
            _builds_a_class,
            f"returns {_DECODES} (got the class _Row, a model class, which takes its fields): {_NOT_THE_TYPE}",
        ),
        (
            _builds_a_parametrized_model,
            f"returns {_DECODES} (got the type _Boxed[int], a model class, which takes its fields): {_NOT_THE_TYPE}",
        ),
    ],
    ids=["async", "no-return", "async-function", "a-model", "a-parametrized-model"],
)
def test_a_decoder_that_builds_no_synchronous_function_is_refused_where_it_is_built(
    build: Callable[[Codec], object], decoder: object, says: str
) -> None:
    """Refuse, naming the codec's ``decoder``, one that is async, forgot its ``return``, or returns an ``async def``.

    Each was taken, and every body failed as the server's unreadable one (``'coroutine' object is not callable``) or
    read as a coroutine; ``check_codec`` said the codec built a decoder for a class it cannot decode, or read back a
    coroutine. A coroutine ``decoder()`` returned is closed unrun, so Python warns of nothing. A model class in place
    of the function, the type it was asked for, or one parametrized, was taken too, and each body was handed to its
    constructor, which takes fields, not bytes.
    """
    with pytest.raises(TypeError) as raised:
        build(_breaking("_Broken", decoder=decoder))
    assert str(raised.value) == f"_Broken.decoder(dict[str, int]) {says}"
    gc.collect()


@pytest.mark.filterwarnings("error")
@pytest.mark.parametrize(
    ("build", "built_for"),
    [
        (lambda codec: writer_for(codec, dict[str, int]), "dict[str, int]"),
        (lambda codec: reader_for(codec, list[int], allow_empty_body=True), "list[object]"),
        (check_codec, "dict[str, int]"),
    ],
    ids=["writer-for", "reader-for-an-empty-body", "check-codec"],
)
@pytest.mark.parametrize(
    ("encoder", "says"),
    [
        (_builds_later, f"is async (it returned a coroutine): {_MEMBERS_SYNCHRONOUS}"),
        (_builds_nothing, f"returns {_ENCODES} (got NoneType)"),
        (
            _builds_an_async_function,
            f"returns {_ENCODES} (got the coroutine function _runs_later): {_MEMBERS_SYNCHRONOUS}",
        ),
        (
            _builds_a_class,
            f"returns {_ENCODES} (got the class _Row, a model class, which takes its fields): {_NOT_THE_TYPE}",
        ),
    ],
    ids=["async", "no-return", "async-function", "a-model"],
)
def test_an_encoder_that_builds_no_synchronous_function_is_refused_where_it_is_built(
    build: Callable[[Codec], object], built_for: str, encoder: object, says: str
) -> None:
    """Refuse, naming the codec's ``encoder``, one that is async, forgot its ``return``, or returns an ``async def``.

    A reader that reads an empty body as an empty array builds one too, to encode it. A model class in place of the
    function is refused where the writer is built too, as a decoder's is, where it failed only at the first write.
    """
    with pytest.raises(TypeError) as raised:
        build(_breaking("_Broken", encoder=encoder))
    assert str(raised.value) == f"_Broken.encoder({built_for}) {says}"
    gc.collect()


@pytest.mark.parametrize(
    ("type_", "read"),
    [(bytes, b"42"), (bytearray, b"42"), (memoryview, b"42"), (int, 42), (float, 42.0)],
    ids=["bytes", "bytearray", "memoryview", "int", "float"],
)
def test_a_class_that_takes_the_bytes_is_a_function_of_them(type_: type, read: object) -> None:
    """Take a builtin class whose call reads a body's bytes as its value as a decoder's or an encoder's function.

    That is ``bytes`` and its views, and ``int`` and ``float``, which read the number the bytes spell: ``int(b"42")``
    is ``42``. A refusal of every class a member returned refused these too, though each read every body.
    """
    codec = _breaking("_Plain", decoder=_builds_its_type, encoder=_builds_its_type)

    assert decode_with(codec, b"42", type_) == read
    assert reader_for(codec, type_)(response(b"42")) == read
    assert writer_for(codec, bytes)(b"42").content == b"42"


@pytest.mark.parametrize(
    "build",
    [
        lambda codec: reader_for(codec, dict[str, int]),
        lambda codec: decode_with(codec, b'{"a": 1}', dict[str, int]),
        check_codec,
    ],
    ids=["reader-for", "decode-with", "check-codec"],
)
@pytest.mark.parametrize(
    ("kind", "got"),
    [
        (str, "the class str"),
        (list, "the class list"),
        (tuple, "the class tuple"),
        (dict, "the class dict"),
        (set, "the class set"),
        (bool, "the class bool"),
        (list[int], "the type list[int]"),
    ],
    ids=["str", "list", "tuple", "dict", "set", "bool", "parametrized"],
)
def test_a_decoder_that_returns_a_builtin_class_that_misreads_bytes_is_refused(
    build: Callable[[Codec], object], kind: object, got: str
) -> None:
    """Refuse a builtin class in the function's place whose call does not read bytes as its value, naming the member.

    Each was taken once only a model class was refused, and misread every body: ``str(b"{}")`` is ``"b'{}'"``,
    ``list(b"ab")`` is ``[97, 98]``, ``bool(b"false")`` is ``True``, and ``dict(b"{}")`` raised its own ``TypeError``
    at the first body.
    """

    def decoder(self: object, type_: object, /) -> object:
        del self, type_
        return kind

    with pytest.raises(TypeError) as raised:
        build(_breaking("_Misreads", decoder=decoder))
    assert str(raised.value) == (
        f"_Misreads.decoder(dict[str, int]) returns {_DECODES} (got {got}, a builtin class whose call does not read "
        f"the bytes as its value): {_NOT_THE_TYPE}"
    )


def _describes_nothing(self: object, error: Exception, /) -> None:
    """Describe nothing, as a ``describe`` that forgot its ``return`` does."""
    del self, error


def _describes_with_a_failure(self: object, error: Exception, /) -> str:
    """Look the error's type up in a table that does not hold it, as a ``describe`` of a few types does."""
    del self
    return {"DecodeError": "malformed"}[type(error).__name__]


async def _describes_later(self: object, error: Exception, /) -> str:
    """Describe *error* later, as an ``async def`` ``describe`` does: calling it makes a coroutine."""
    del self
    return type(error).__name__


#: A body a codec of ``dict[str, int]`` refuses, holding what may be a credential, which no refusal may repeat.
_MISTYPED: Final = b'{"a": "sk-planted"}'


async def _read_through_a_client(codec: Codec) -> object:
    """Read :data:`_MISTYPED` with *codec*, as a call does."""
    fake = FakeTransport().reply("GET", "/rows", httpx2.Response(200, content=_MISTYPED))
    async with Client(base_url="https://api.test", http=HttpOptions(transport=fake)) as client:
        return await client.get("rows", expect=reader_for(codec, dict[str, int]))


async def _decode_directly(codec: Codec) -> object:
    """Read :data:`_MISTYPED` with *codec*, as ``decode_with`` does."""
    return decode_with(codec, _MISTYPED, dict[str, int])


async def _check(codec: Codec) -> object:
    """Hold *codec* to the promises, as ``check_codec`` does."""
    check_codec(codec)
    return None


#: Each ``describe`` that returns no message, with what its refusal says after the member's name.
_NO_MESSAGE: Final = pytest.mark.parametrize(
    ("describe", "says"),
    [
        (_describes_nothing, "returns a str, a message for one of its errors (got NoneType)"),
        (
            _describes_with_a_failure,
            "raised KeyError describing ValidationError, one of its errors: it returns a message for each, a str",
        ),
        (_describes_later, f"is async (it returned a coroutine): {_MEMBERS_SYNCHRONOUS}"),
    ],
    ids=["no-return", "raises", "async"],
)


@pytest.mark.filterwarnings("error")
@pytest.mark.parametrize("read", [_read_through_a_client, _decode_directly, _check], ids=["call", "decode", "check"])
@_NO_MESSAGE
async def test_a_describe_that_returns_no_message_is_the_codecs_bug(
    read: Callable[[Codec], Awaitable[object]], describe: object, says: str
) -> None:
    """Raise ``TypeError`` naming the codec's ``describe``, as it is, for one that returns no ``str`` or raises.

    A call raised it as the server's unreadable body (``object of type 'NoneType' has no len()``), and
    ``check_codec`` as an error the codec does not list. A coroutine it returned is closed unrun.
    """
    with pytest.raises(TypeError) as raised:
        await read(_breaking("_Broken", describe=describe))
    assert str(raised.value) == f"_Broken.describe() {says}"
    assert is_reader_misuse(raised.value), "a call raises it as it is, never as the server's unreadable body"
    gc.collect()


def _decodes_quoting(self: object, type_: object, /) -> Callable[[bytes], object]:
    """Build a decoder that refuses every body with an error that quotes it, as many libraries' errors do."""
    del self, type_

    def decode(content: bytes) -> object:
        msg = f"not a dict[str, int]: {content!r}"
        raise msgspec.ValidationError(msg)

    return decode


@pytest.mark.filterwarnings("error")
@_NO_MESSAGE
async def test_a_describe_that_returns_no_message_chains_nothing_that_quotes_the_body(
    describe: object, says: str
) -> None:
    """Keep the codec's error, which quotes the body here, out of the traceback ``logger.exception`` would log.

    What ``describe`` raised is chained, without that error as its context, so the traceback shows where it failed.
    """
    with pytest.raises(TypeError, match=re.escape(says)) as raised:
        await _read_through_a_client(_breaking("_Broken", decoder=_decodes_quoting, describe=describe))
    shown = "".join(traceback.format_exception(raised.value))
    assert "sk-planted" not in shown
    assert ("KeyError: 'ValidationError'" in shown) is (describe is _describes_with_a_failure)
    gc.collect()


def _encodes_text(self: object, type_: TypeForm[object], /) -> Callable[[object], str]:
    """Encode a value as JSON text, a ``str``, where a codec writes bytes."""
    del self
    encode = msgspec_flavor.CODEC.encoder(type_)
    return lambda value: encode(value).decode()


def test_an_encoder_that_writes_text_is_named_not_the_option_it_feeds() -> None:
    """Name the codec's ``encoder`` for one that writes a ``str``, where ``content=`` or ``empty=`` was blamed.

    Neither is an option the caller wrote: the writer and the reader built them from what the encoder wrote.
    """
    codec = _breaking("_WritesText", encoder=_encodes_text)
    write = writer_for(codec, dict[str, int])
    with pytest.raises(TypeError) as raised:
        write({"a": 1})
    assert str(raised.value) == (
        "_WritesText.encoder(dict[str, int]) returned a function that encodes to str, not bytes: a writer sends the "
        "encoded body as bytes"
    )
    with pytest.raises(TypeError, match=r"^_WritesText\.encoder\(list\[object\]\) returned a function that encodes "):
        reader_for(codec, list[int], allow_empty_body=True)


def test_the_conformance_check_asks_a_codec_to_write_bytes() -> None:
    """Fail a codec that writes text, which ``check_codec`` passed, since a decode reads text as its UTF-8 bytes.

    It raises what a writer of the codec raises, as it does for every member that breaks the protocol.
    """
    with pytest.raises(TypeError) as raised:
        check_codec(_breaking("_WritesText", encoder=_encodes_text))
    assert str(raised.value) == (
        "_WritesText.encoder(dict[str, int]) returned a function that encodes to str, not bytes: a writer sends the "
        "encoded body as bytes"
    )


#: Content types no header can carry, each with the error and what its refusal says after the option.
_UNSENDABLE_CONTENT_TYPES: Final = pytest.mark.parametrize(
    ("content_type", "error", "says"),
    [
        ("application/json\r\nX-Injected: 1", ValueError, r"takes header values with no CR, LF or NUL \(got one under"),
        ("application/json\n", ValueError, r"takes header values with no CR, LF or NUL \(got one under 'Content-Type'"),
        ("application/json\0", ValueError, r"takes header values with no CR, LF or NUL"),
        ("application/jsön", ValueError, r"takes header values in ASCII, as httpx2 writes them"),
        ("application/json; charset=é", ValueError, r"takes header values in ASCII, as httpx2 writes them"),
        ("application/json;\0", ValueError, r"takes header values with no CR, LF or NUL"),
        ("application/json; a=\r", ValueError, r"takes header values with no CR, LF or NUL"),
        ("", ValueError, r"takes a media type, such as 'application/json' \(got ''\)$"),
        (" ", ValueError, r"takes a media type, such as 'application/json' \(got ' '\)$"),
    ],
    ids=["crlf", "lf", "nul", "not-ascii", "parameter-not-ascii", "parameter-nul", "parameter-cr", "empty", "blank"],
)


@_UNSENDABLE_CONTENT_TYPES
def test_an_encoded_body_refuses_a_content_type_no_header_can_carry(
    content_type: str, error: type[Exception], says: str
) -> None:
    """Refuse a content type no request can send, or none at all, where the body is built.

    A line break was sent as written and failed the call as one that could not be encoded, over HTTP/1.1; an empty
    one sent ``Content-Type:`` with no value, where ``Expect(accept="")`` is refused.
    """
    with pytest.raises(error, match=rf"^content_type= {says}"):
        EncodedBody(b"{}", content_type)


@_UNSENDABLE_CONTENT_TYPES
def test_a_writer_refuses_a_codecs_media_type_no_header_can_carry(
    content_type: str, error: type[Exception], says: str
) -> None:
    """Refuse such a ``media_type`` where the writer is built, naming the codec's member, not ``content_type=``."""
    with pytest.raises(error, match=rf"^_Unsendable\.media_type {says}"):
        writer_for(_breaking("_Unsendable", media_type=content_type), dict[str, int])


@_UNSENDABLE_CONTENT_TYPES
def test_the_conformance_check_refuses_a_media_type_no_header_can_carry(
    content_type: str, error: type[Exception], says: str
) -> None:
    """Raise what a writer raises for such a ``media_type``, as for every member that breaks the protocol.

    The check matched it against the media type pattern alone, which takes any parameters, so it passed a codec whose
    ``media_type`` holds a character outside ASCII, a NUL or a CR after its ``;``, and failed an empty one with an
    ``AssertionError`` of its own words.
    """
    with pytest.raises(error, match=rf"^_Unsendable\.media_type {says}"):
        check_codec(_breaking("_Unsendable", media_type=content_type))


def test_a_writer_refuses_a_codecs_media_type_that_is_no_text() -> None:
    """Refuse a ``media_type`` that is not a ``str``, naming the codec's member."""
    message = r"^_Untyped\.media_type takes a media type, such as 'application/json' \(got NoneType\)$"
    with pytest.raises(TypeError, match=message):
        writer_for(_breaking("_Untyped", media_type=None), dict[str, int])


@pytest.mark.parametrize(
    ("media_type", "got"), [(None, "NoneType"), (b"application/json", "bytes")], ids=["none", "bytes"]
)
def test_the_conformance_check_names_a_media_type_that_is_no_text(media_type: object, got: str) -> None:
    """Raise the ``TypeError`` a writer raises for a ``media_type`` that is not a ``str``, naming the codec's member.

    The check matched it against a pattern, and failed with ``re``'s own ``TypeError: expected string or bytes-like
    object``, which named nothing.
    """
    with pytest.raises(TypeError) as raised:
        check_codec(_breaking("_Untyped", media_type=media_type))
    assert str(raised.value) == f"_Untyped.media_type takes a media type, such as 'application/json' (got {got})"


@pytest.mark.parametrize(
    "media_type",
    ["json", "application/", "/json", "application json", "application/json/x", "application/json "],
    ids=["no-subtype", "empty-subtype", "empty-type", "space", "two-slashes", "trailing-space"],
)
def test_a_writer_refuses_a_codecs_media_type_that_is_no_type_and_subtype(media_type: str) -> None:
    """Refuse a ``media_type`` that is not ``type/subtype``, where the writer is built, as ``check_codec`` fails it.

    The writer took it, and sent it as every call's ``Content-Type``.
    """
    with pytest.raises(
        ValueError, match=r"^_Shapeless\.media_type takes a media type, a type/subtype such as "
    ) as raised:
        writer_for(_breaking("_Shapeless", media_type=media_type), dict[str, int])
    assert str(raised.value).endswith(f"(got {media_type!r})")


@pytest.mark.parametrize(
    "content_type",
    ["json", "application/", "/json", "application json", "application/json/x", "application/json "],
    ids=["no-subtype", "empty-subtype", "empty-type", "space", "two-slashes", "trailing-space"],
)
def test_an_encoded_body_and_the_conformance_check_refuse_what_a_writer_refuses(content_type: str) -> None:
    """Refuse a content type that is not ``type/subtype`` where the body is built, and in ``check_codec``, alike.

    An ``EncodedBody`` took ``"json"``, which a writer refuses as a codec's ``media_type``, and sent it as the call's
    ``Content-Type``; ``check_codec`` failed it with an ``AssertionError`` of its own words, not the writer's.
    """
    message = rf"takes a media type, a type/subtype such as 'application/json' \(got {re.escape(repr(content_type))}\)$"
    with pytest.raises(ValueError, match=rf"^content_type= {message}"):
        EncodedBody(b"{}", content_type)
    with pytest.raises(ValueError, match=rf"^_Shapeless\.media_type {message}"):
        check_codec(_breaking("_Shapeless", media_type=content_type))


def test_a_writer_sends_a_media_type_with_parameters() -> None:
    """Take a media type with parameters, ``type/subtype; name=value``, as a ``Content-Type`` carries them."""
    write = writer_for(_breaking("_Parameters", media_type="application/json; charset=utf-8"), dict[str, int])

    assert write({"a": 1}).content_type == "application/json; charset=utf-8"


# --- The two flavors fail alike ---


#: Each flavor's builder that takes a type, with what it does with one and how its refusal spells the call to write.
_TYPE_TAKERS: Final = pytest.mark.parametrize(
    ("build", "verb", "call"),
    [
        (lambda flavor, type_: flavor.reader(type_), "decode", "reader({})"),
        (lambda flavor, type_: flavor.writer(type_), "encode", "writer({})"),
        (lambda flavor, type_: flavor.decode(b"{}", type_), "decode", "decode(..., {})"),
    ],
    ids=["reader", "writer", "decode"],
)


@pytest.mark.parametrize("flavor", [msgspec_flavor, pydantic_flavor], ids=["msgspec", "pydantic"])
@_TYPE_TAKERS
@pytest.mark.parametrize("name", ["_Row", "int", "list[int]"], ids=["model", "builtin", "expression"])
def test_both_flavors_refuse_a_types_name_where_the_type_goes(
    flavor: ModuleType, build: Callable[[ModuleType, object], object], verb: str, call: str, name: str
) -> None:
    """Refuse a string, a forward reference, with ``TypeError`` saying to write the type itself, in either flavor.

    msgspec refused one in its own words (``Type ''_Row'' is not supported``); pydantic resolved one in its own module,
    so a model of yours failed at the first body with ``PydanticUserError``, while ``'int'`` read. A ``decode`` is told
    to write ``decode(..., int)``, not a reader.
    """
    with pytest.raises(TypeError) as raised:
        build(flavor, name)
    assert str(raised.value) == (
        f"{flavor.__name__} cannot {verb} {name!r}, a string: write the type itself, {call.format(name)}, not its name"
    )


@pytest.mark.parametrize("flavor", [msgspec_flavor, pydantic_flavor], ids=["msgspec", "pydantic"])
@_TYPE_TAKERS
@pytest.mark.parametrize(
    ("type_", "name"),
    [
        (list["_Row"], "_Row"),
        (dict[str, "_Row"], "_Row"),
        (Optional["_Row"], "_Row"),
        (Annotated["_Row", "a row"], "_Row"),
        (list["int"], "int"),
    ],
    ids=["list", "dict-value", "optional", "annotated", "builtin"],
)
def test_both_flavors_refuse_a_types_name_anywhere_in_the_expression(
    flavor: ModuleType,
    build: Callable[[ModuleType, object], object],
    verb: str,
    call: str,
    type_: object,
    name: str,
) -> None:
    """Refuse a type expression that names a type with a string, a forward reference, wherever it holds one.

    pydantic took ``list["Order"]``, and every call raised ``PydanticUserError``, not a ``ClientError``, while msgspec
    refused it in its own words.
    """
    del call
    with pytest.raises(TypeError) as raised:
        build(flavor, type_)
    assert str(raised.value) == (
        f"{flavor.__name__} cannot {verb} {type_text(type_)}, which names a type with the string {name!r}: write the "
        f"type itself, {name}, not its name"
    )


@pytest.mark.parametrize("flavor", [msgspec_flavor, pydantic_flavor], ids=["msgspec", "pydantic"])
@pytest.mark.parametrize(
    ("build", "verb", "call"),
    [
        (reader_for, "decode", "reader_for(..., {})"),
        (writer_for, "encode", "writer_for(..., {})"),
        (lambda codec, type_: decode_with(codec, b"1", type_), "decode", "decode_with(..., {})"),
        (lambda codec, type_: codec.decoder(type_), "decode", "{}"),
        (lambda codec, type_: codec.encoder(type_), "encode", "{}"),
    ],
    ids=["reader-for", "writer-for", "decode-with", "decoder", "encoder"],
)
def test_a_types_name_with_a_flavors_codec_is_told_the_call_it_made(
    flavor: ModuleType, build: Callable[[Codec, object], object], verb: str, call: str
) -> None:
    """Spell the fix in the call that was made, ``decode_with(..., int)``, not in the flavor's own ``reader(int)``.

    ``decode_with(CODEC, b"1", "int")``, ``reader_for(CODEC, "X")`` and ``writer_for(CODEC, "X")`` were told to write
    ``reader(...)`` or ``writer(...)``, calls they never made; a codec's member called as it is names the type alone.
    """
    with pytest.raises(TypeError) as raised:
        build(flavor.CODEC, "int")
    assert str(raised.value) == (
        f"{flavor.__name__} cannot {verb} 'int', a string: write the type itself, {call.format('int')}, not its name"
    )


@pytest.mark.parametrize("flavor", [msgspec_flavor, pydantic_flavor], ids=["msgspec", "pydantic"])
def test_both_flavors_take_a_string_that_is_a_value_not_a_type(flavor: ModuleType) -> None:
    """Take a ``Literal``'s strings and an ``Annotated``'s string metadata: values, which name no type."""
    assert flavor.decode(b'"a"', Literal["a", "b"]) == "a"
    assert flavor.decode(b"1", Annotated[int, "a count"]) == 1
    assert flavor.writer(Literal["a", "b"])("a").content == b'"a"'


class _Failing(BaseModel):
    """A model whose own serializer fails: no class of the value is at fault."""

    value: int

    @field_serializer("value")
    def _refuse(self, value: int) -> int:
        del value
        msg = "not today"
        raise ValueError(msg)


@pytest.mark.parametrize("drop_none", [False, True], ids=["as-written", "dropping-none"])
def test_both_flavors_writers_refuse_a_value_of_a_class_their_library_cannot_encode_alike(*, drop_none: bool) -> None:
    """Raise ``TypeError`` naming the writer and the class, in either flavor, with the library's own error chained.

    msgspec raised its own ``TypeError`` (``Encoding objects of type _Model is unsupported``), and pydantic its
    ``PydanticSerializationError``.
    """
    with pytest.raises(TypeError) as by_msgspec:
        msgspec_flavor.writer(_Row, drop_none=drop_none)(cast("Any", _Model(value=1)))
    assert str(by_msgspec.value) == (
        "headgate.msgspec.writer(_Row) cannot encode _Model, a class msgspec does not know: declare it as a "
        "msgspec.Struct, a dataclass or a TypedDict, and use headgate.pydantic.writer for a pydantic model"
    )
    assert isinstance(by_msgspec.value.__cause__, TypeError)
    with pytest.raises(TypeError) as by_pydantic:
        pydantic_flavor.writer(_Model, drop_none=drop_none)(cast("Any", _Row(value=1)))
    assert str(by_pydantic.value) == (
        "headgate.pydantic.writer(_Model) cannot encode _Row, a class pydantic has no serializer for: declare it as a "
        "pydantic model or a dataclass, and use headgate.msgspec.writer for a msgspec.Struct"
    )
    assert isinstance(by_pydantic.value.__cause__, PydanticSerializationError)


def test_a_writers_failure_that_names_no_class_is_raised_as_its_library_raised_it() -> None:
    """Raise a failure no class of the value causes as the library raised it, as ``to_builtins`` does."""
    with pytest.raises(TypeError, match=r"^Only dicts with str-like or number-like keys are supported$"):
        msgspec_flavor.writer(object)({(1,): 2})
    with pytest.raises(PydanticSerializationError, match="not today"):
        pydantic_flavor.writer(_Failing)(_Failing(value=1))


def test_both_flavors_to_builtins_refuse_a_class_they_cannot_convert_alike() -> None:
    """Name the class msgspec cannot convert, as the pydantic flavor names one, with msgspec's error chained."""
    with pytest.raises(TypeError) as refused:
        msgspec_flavor.to_builtins({"rows": [_Model(value=1)]})
    assert str(refused.value) == (
        "headgate.msgspec cannot convert _Model to builtins, a class msgspec does not know: declare it as a "
        "msgspec.Struct, a dataclass or a TypedDict, and use headgate.pydantic.to_builtins for a pydantic model"
    )
    assert isinstance(refused.value.__cause__, TypeError)


# --- The conformance check refuses a codec that breaks a promise ---


class _ForgetsValues(MsgspecCodec):
    @override
    def decoder[T](self, type_: TypeForm[T], /) -> Callable[[bytes], T]:
        decode = super().decoder(type_)

        def _decode(content: bytes) -> T:
            decoded = decode(content)
            return type(decoded)() if isinstance(decoded, dict) else decoded

        return _decode


class _IgnoresTypes(MsgspecCodec):
    @override
    def decoder[T](self, type_: TypeForm[T], /) -> Callable[[bytes], T]:
        super().decoder(type_)  # refuses a type it cannot decode, as check_codec asks first
        return cast("Callable[[bytes], T]", super().decoder(object))


class _QuotesTheInput(MsgspecCodec):
    @override
    def decoder[T](self, type_: TypeForm[T], /) -> Callable[[bytes], T]:
        decode = super().decoder(type_)

        def _decode(content: bytes) -> T:
            try:
                return decode(content)
            except msgspec.DecodeError as exc:
                msg = f"bad body {content!r}"
                raise msgspec.ValidationError(msg) from exc

        return _decode


class _QuotesTheKeys(MsgspecCodec):
    @override
    def decoder[T](self, type_: TypeForm[T], /) -> Callable[[bytes], T]:
        decode = super().decoder(type_)

        def _decode(content: bytes) -> T:
            try:
                return decode(content)
            except msgspec.ValidationError as exc:
                msg = f"bad keys {sorted(msgspec.json.decode(content))}"
                raise msgspec.ValidationError(msg) from exc

        return _decode


class _ChainsTheInput(MsgspecCodec):
    @override
    def decoder[T](self, type_: TypeForm[T], /) -> Callable[[bytes], T]:
        decode = super().decoder(type_)

        def _decode(content: bytes) -> T:
            try:
                return decode(content)
            except msgspec.ValidationError:
                msg = "the body is of another type"
                raise DecodeError(msg) from ValueError(content)

        return _decode


class _UnlistedError(MsgspecCodec):
    errors: ClassVar[tuple[type[Exception], ...]] = (_ShapeError,)


class _UnlistedLoneError(MsgspecCodec):
    """A codec whose ``errors`` is one class, as a codec may give it, which does not list what it raises."""

    errors: ClassVar[Any] = _ShapeError


class _RejectsUnknownFields(MsgspecCodec):
    @override
    def decoder[T](self, type_: TypeForm[T], /) -> Callable[[bytes], T]:
        decode = super().decoder(type_)

        def _decode(content: bytes) -> T:
            if b"added_by_the_provider" in content:
                msg = "unknown field"
                raise msgspec.ValidationError(msg)
            return decode(content)

        return _decode


class _MisreadsRecords(MsgspecCodec):
    @override
    def decoder[T](self, type_: TypeForm[T], /) -> Callable[[bytes], T]:
        decode = super().decoder(type_)
        if type_ is _Row:
            return lambda _content: decode(b'{"value": 2}')
        return decode


class _CoercesStrings(MsgspecCodec):
    @override
    def decoder[T](self, type_: TypeForm[T], /) -> Callable[[bytes], T]:
        decode = super().decoder(type_)

        def _decode(content: bytes) -> T:
            try:
                return decode(content)
            except msgspec.ValidationError:
                return decode(re.sub(rb':\s*"[^"]*"', b":0", content))

        return _decode


class _CoercesNumericStrings(MsgspecCodec):
    """msgspec's lax mode: ``"1"`` reads as ``1``, while a string that is no number is still refused."""

    @override
    def decoder[T](self, type_: TypeForm[T], /) -> Callable[[bytes], T]:
        super().decoder(type_)  # refuses a type it cannot decode, as check_codec asks first
        return cast("Callable[[bytes], T]", msgspec.json.Decoder(type_, strict=False).decode)


class _ReadsMalformedBodiesAsEmpty(MsgspecCodec):
    @override
    def decoder[T](self, type_: TypeForm[T], /) -> Callable[[bytes], T]:
        decode = super().decoder(type_)

        def _decode(content: bytes) -> T:
            try:
                return decode(content)
            except msgspec.ValidationError:
                raise
            except msgspec.DecodeError:
                return decode(b"{}")

        return _decode


class _ReadsRecordsAsDicts(MsgspecCodec):
    @override
    def decoder[T](self, type_: TypeForm[T], /) -> Callable[[bytes], T]:
        return cast("Callable[[bytes], T]", super().decoder(dict[str, object] if type_ is _Row else type_))


class _BuildsRecordsUnchecked(MsgspecCodec):
    """Strict for the built-in containers, but builds a record by calling it, checking no field: ``"1"`` stays text."""

    @override
    def decoder[T](self, type_: TypeForm[T], /) -> Callable[[bytes], T]:
        if type_ is not _Row:
            return super().decoder(type_)
        return lambda content: cast("T", _Row(value=msgspec.json.decode(content).get("value")))


class _ReadsRecordsAsObjects(MsgspecCodec):
    """Checks a record's fields, but takes its body for an object: an array raises ``AttributeError``."""

    @override
    def decoder[T](self, type_: TypeForm[T], /) -> Callable[[bytes], T]:
        decode = super().decoder(type_)
        if type_ is not _Row:
            return decode
        return lambda content: decode(msgspec.json.encode(dict(msgspec.json.decode(content).items())))


@pytest.mark.parametrize(
    ("codec", "message"),
    [
        (_ForgetsValues(), r"^_ForgetsValues wrote \{'a': 1\} and read back \{\}"),
        (_IgnoresTypes(), r"^_IgnoresTypes accepted a string where an int is declared"),
        (_CoercesStrings(), r"^_CoercesStrings accepted a string where an int is declared as \{'a': 0\}"),
        (
            _CoercesNumericStrings(),
            r"^_CoercesNumericStrings accepted a numeric string where an int is declared as \{'a': 1\}",
        ),
        (_ReadsMalformedBodiesAsEmpty(), r"^_ReadsMalformedBodiesAsEmpty accepted a cut-short body as \{\}"),
        (_QuotesTheInput(), r"^_QuotesTheInput\.describe\(\) repeats the input \(.*bad body"),
        (_QuotesTheKeys(), r"^_QuotesTheKeys\.describe\(\) repeats the input \(.*bad keys"),
        (_ChainsTheInput(), r"^_ChainsTheInput's refusal repeats the input in its traceback: .* chains"),
        (
            _UnlistedError(),
            r"^_UnlistedError raised ValidationError for a string where an int is declared, which is not one of",
        ),
        (
            _UnlistedLoneError(),
            (
                r"^_UnlistedLoneError raised ValidationError for a string where an int is declared, which is not one "
                r"of its errors \['_ShapeError'\]"
            ),
        ),
        (_RejectsUnknownFields(), r"^_RejectsUnknownFields refused a body with a field .* does not declare"),
        (_MisreadsRecords(), r"^_MisreadsRecords read _Row\(value=2\) from a body with a field"),
        (_ReadsRecordsAsDicts(), r"^_ReadsRecordsAsDicts read \{'value': 1, .*\} from a body with a field"),
        (
            _BuildsRecordsUnchecked(),
            r"^_BuildsRecordsUnchecked accepted a record whose int field holds a numeric string as _Row\(value='1'\)",
        ),
        (
            _ReadsRecordsAsObjects(),
            r"^_ReadsRecordsAsObjects raised AttributeError for an array where a record is declared, which is not one",
        ),
    ],
    ids=[
        "round-trip",
        "strict",
        "coercing",
        "coercing-numbers",
        "cut-short",
        "quiet",
        "quiet-keys",
        "quiet-chain",
        "errors",
        "lone-error",
        "unknown-field",
        "record",
        "record-shape",
        "record-field",
        "record-array",
    ],
)
def test_the_conformance_check_names_the_promise_a_codec_breaks(codec: Codec, message: str) -> None:
    """Fail with a message naming the codec and the promise it broke."""
    with pytest.raises(AssertionError, match=message):
        check_codec(codec, record=_Row)


def test_the_unknown_field_promise_needs_a_record() -> None:
    """Check every other promise when no record type is given."""
    check_codec(_RejectsUnknownFields())


@pytest.mark.parametrize(
    ("codec", "flavor"),
    [(msgspec_flavor.CODEC, "msgspec"), (pydantic_flavor.CODEC, "pydantic")],
    ids=["msgspec", "pydantic"],
)
def test_a_record_given_by_its_name_is_told_to_write_the_check_with_the_type(codec: Codec, flavor: str) -> None:
    """Say to write ``check_codec(..., record=Row)`` for a record given as its name: the call that was made.

    The refusal said to write ``decode_with(..., Row)``, the call the check makes inside, which the caller never wrote.
    """
    with pytest.raises(TypeError) as raised:
        check_codec(codec, record=cast("Any", "Row"))
    assert str(raised.value) == (
        f"headgate.{flavor} cannot decode 'Row', a string: write the type itself, check_codec(..., record=Row), not "
        "its name"
    )


class _EndsInANewline(MsgspecCodec):
    """JSON ending in a newline, as NDJSON and orjson's ``OPT_APPEND_NEWLINE`` write it: a conforming codec."""

    @override
    def encoder[T](self, type_: TypeForm[T], /) -> Callable[[T], bytes]:
        encode = super().encoder(type_)
        return lambda value: encode(value) + b"\n"


def test_a_codec_whose_bodies_end_in_a_delimiter_passes() -> None:
    """Cut a body short enough to break it, though dropping only its final newline would leave it whole."""
    check_codec(_EndsInANewline(), record=_Row)


# --- msgspec is an extra ---


def test_importing_without_msgspec_names_the_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the import with the install hint when msgspec is missing, chained to the original ``ImportError``."""
    monkeypatch.setitem(sys.modules, "msgspec", None)
    monkeypatch.delitem(sys.modules, "headgate.msgspec")
    monkeypatch.delitem(sys.modules, "headgate._msgspec")
    with pytest.raises(ImportError, match=r"pip install headgate\[msgspec\]") as caught:
        importlib.import_module("headgate.msgspec")
    assert isinstance(caught.value.__cause__, ImportError)
