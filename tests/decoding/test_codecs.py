# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""``Codec``: the interface to a serialization library, the readers and writers built on one, and its conformance check.

The core imports no serialization library. These tests drive it with codecs of their own, built on msgspec but
changed in one way each, so that what the core does with a codec, and what ``check_codec`` refuses, is pinned
independently of any one library.
"""

from __future__ import annotations

import importlib
import json
import re
import sys
import traceback
from typing import TYPE_CHECKING, Any, ClassVar, Final, cast, override

import httpx2
import msgspec
import pytest
from pydantic import BaseModel

from headgate import Client, Codec, EncodedBody, HttpOptions, decode_with, nothing, reader_for, writer_for
from headgate import msgspec as msgspec_flavor
from headgate import pydantic as pydantic_flavor
from headgate._failures import MESSAGE_TEXT_LIMIT
from headgate.errors import DecodeError, ResponseParseError
from headgate.msgspec import MsgspecCodec
from headgate.testing import FakeTransport, check_codec
from tests.support.responses import response

if TYPE_CHECKING:
    from collections.abc import Callable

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


# --- The conformance check refuses a codec that breaks a promise ---


class _BadMediaType(MsgspecCodec):
    media_type: ClassVar[str] = "json"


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
        (_BadMediaType(), r"^_BadMediaType\.media_type 'json' is not a media type"),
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
        "media-type",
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
