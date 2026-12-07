# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Codecs: what headgate needs of a serialization library, and the readers and writers built on one.

The core imports no serialization library. A :class:`Codec` is the one interface between them: how the library reads
bytes into a type expression and writes a value back, the media type of its bytes, which of its exceptions mean a body
of the wrong shape, and how to describe one without repeating the input. :func:`reader_for` and :func:`writer_for`
build a reader and a writer on any codec, and :func:`decode_with` decodes bytes that are not a whole response.

``headgate.msgspec`` and ``headgate.pydantic`` are two codecs. :func:`headgate.testing.check_codec` holds any codec to
the promises theirs keep: strict types, unknown fields ignored, malformed bytes refused, and messages that never quote
the input.
"""

from collections.abc import Callable, Coroutine
from contextvars import ContextVar
from typing import Annotated, Final, ForwardRef, Literal, Protocol, cast, get_args, get_origin, runtime_checkable

from typing_extensions import TypeForm

from headgate._core import check_kind, is_model_class, named, type_text
from headgate._failures import NESTED_TOO_DEEPLY, reader_misuse, shorten
from headgate._request_body import EncodedBody, Writer, check_content_type
from headgate._responses import Reader, _body_reader, async_kind
from headgate.errors import DecodeError, RefusedError

__all__ = ["Codec", "decode_with", "drop_none", "reader_for", "writer_for"]


@runtime_checkable
class Codec(Protocol):
    """A serialization library, as headgate uses one.

    * ``media_type``: what its bytes are (``"application/json"``, ``"application/msgpack"``): the ``Content-Type`` a
      writer sends, so text a header can carry.
    * ``errors``: the exceptions it raises for bytes that are malformed or do not match the type, a tuple of
      exception classes, or one alone, as ``except`` takes them. A reader turns them into
      :class:`~headgate.errors.DecodeError`, which a call raises as ``ResponseParseError``, so a library's own
      validation error never escapes the ``ClientError`` tree.
    * ``decoder(type_)`` and ``encoder(type_)``: a function reading bytes into the type expression, and one writing a
      value of it back as ``bytes``. Each is built once per type, so a library that compiles a type (a msgspec
      decoder, a pydantic adapter) does so once. ``decoder`` raises ``TypeError`` for a type the library cannot
      decode, so a reader of one fails where it is built rather than at its first body.

    A codec handles the built-in containers (``dict``, ``list`` and the scalars in them) besides its own record types:
    :func:`reader_for` encodes an empty ``list[object]`` for ``allow_empty_body=True``, and
    :func:`headgate.testing.check_codec` writes and reads ``dict[str, int]`` and ``dict[str, str]``.
    * ``describe(error)``: a message for one of ``errors``, a ``str`` that never quotes the input, since the body may
      carry a credential. The reader bounds its length.

    It is ``runtime_checkable``: ``isinstance(value, Codec)`` asks whether *value* has the five members, as every
    function here that takes a codec does, refusing anything else with ``TypeError``, and a codec's class too, which
    has them as functions: pass an instance. They refuse ``errors`` that ``except`` does not take the same way: a
    list, or anything but exception classes.

    Each member is synchronous, as is each function ``decoder`` and ``encoder`` build: a reader and a writer call them
    and never await. A member that breaks this protocol raises ``TypeError`` naming it, never ``ResponseParseError`` or
    an option the caller did not write: a ``decoder`` or an ``encoder`` that is async, returns no function (a forgotten
    ``return``, or a model class in its place, such as the type it was asked for, and for a ``decoder`` a builtin class
    whose call does not read bytes as its value, such as ``str``: ``str(b"{}")`` is ``"b'{}'"``) or returns an async
    one, where the reader or the writer is built; a ``media_type`` that is not a ``str``, where the writer is built; an
    encoder's function that writes anything but ``bytes``, when the writer is called; and a ``describe`` that raises or
    returns anything but a ``str``, at the first error it describes, which a call raises as it is. A ``media_type``
    that is empty, is not ``type/subtype`` or no header can carry raises ``ValueError`` where the writer is built, as an
    :class:`~headgate.EncodedBody`'s ``content_type`` does.
    """

    @property
    def media_type(self) -> str:
        """The media type of the bytes this codec reads and writes."""
        ...

    @property
    def errors(self) -> tuple[type[Exception], ...]:
        """The exceptions this codec raises for malformed or mistyped bytes."""
        ...

    def decoder[T](self, type_: TypeForm[T], /) -> Callable[[bytes], T]:
        """Return a function that reads bytes into the type expression *type_*."""
        ...

    def encoder[T](self, type_: TypeForm[T], /) -> Callable[[T], bytes]:
        """Return a function that writes a value of the type expression *type_* as bytes."""
        ...

    def describe(self, error: Exception, /) -> str:
        """Return a message for *error*, one of :attr:`errors`, that does not quote the input."""
        ...


#: What a ``codec=`` takes, for the refusal of anything else.
_CODEC_WANTED: Final = "a Codec, such as headgate.msgspec.CODEC"

#: What a codec's ``errors`` holds, as ``except`` takes it, for the refusal of anything else.
_ERRORS_WANTED: Final = "an exception class, or a tuple of them, such as (ValueError, KeyError)"

#: How the call that asks a codec's member for a decoder or an encoder is spelled, ``{}`` standing for the type, so a
#: flavor's refusal of a type's name says what to write in that call. Unset for a member called as it is.
_ASKED_BY: Final = ContextVar[str | None]("headgate_codec_asked_by", default=None)


def check_is_codec(codec: object) -> None:
    """Refuse a *codec* that is not a :class:`Codec`, is a codec's class, or has ``errors`` no ``except`` takes.

    :raises TypeError: naming ``codec=``, and saying to pass an instance for a codec's class; and naming the codec's
        ``errors`` for anything but an exception class or a tuple of them, which a reader catches with ``except``: a
        list, or a name or a class that is no exception, would read every valid body, and fail on a malformed one as
        the server's unreadable body.
    """
    if isinstance(codec, type) and isinstance(codec, Codec):
        name = codec.__name__
        msg = f"codec= takes {_CODEC_WANTED} (got the class {name}): pass an instance, such as {name}()"
        raise TypeError(msg)
    check_kind("codec", codec, Codec, _CODEC_WANTED)
    # Read past the declared type, a tuple: a codec of your own holds what it holds.
    errors: object = getattr(codec, "errors", None)
    lone = not isinstance(errors, tuple)
    for error in (errors,) if lone else cast("tuple[object, ...]", errors):
        if not (isinstance(error, type) and issubclass(error, Exception)):
            among = "" if lone else " among them"
            msg = f"{type(codec).__name__}.errors takes {_ERRORS_WANTED} (got {named(error)}{among})"
            raise TypeError(msg)


#: What :func:`decode_with` says of a ``str`` UTF-8 cannot encode.
_LONE_SURROGATE: Final = "not UTF-8 text: it holds a lone surrogate"

#: What :func:`decode_with` says of a JSON string whose bytes are not UTF-8: msgspec counts the bad byte within the
#: string that holds it, not the body, so no byte is named.
_NOT_UTF8: Final = "not UTF-8 text: a JSON string holds bytes that are not UTF-8"


#: Why a codec's member, or a function it builds, is refused for being async.
_SYNCHRONOUS: Final = (
    "a codec's members, and the functions they build, are synchronous functions, which readers and writers call "
    "without awaiting: write def, not async def"
)


def _refuse_coroutine(member: str, made: object) -> None:
    """Refuse *made*, what the codec's *member* returned, when it is a coroutine: *member* is an ``async def``.

    The coroutine is closed unrun, so Python does not warn that it was never awaited.

    :raises TypeError: marked as a reader's misuse, naming *member* and saying it is async, with nothing chained: a
        ``describe`` refused here was describing an error that may quote the body.
    """
    if isinstance(made, Coroutine):
        made.close()
        msg = f"{member} is async (it returned a coroutine): {_SYNCHRONOUS}"
        raise reader_misuse(msg) from None


#: What a refusal of a class in the place of a codec's function says to return instead.
_NOT_THE_TYPE: Final = "return the function the library builds for the type, not the type itself"


def _built(called: str, made: object, wanted: str) -> None:
    """Refuse *made*, what a codec's member returned when *called*, unless it is a synchronous function: *wanted*.

    :raises TypeError: naming the member as it was called, ``Codec.decoder(list[Order])``, for a coroutine (an
        ``async def`` member), anything that cannot be called (``None``, from a forgotten ``return``), a model class,
        such as the type the member was asked for, or one parametrized (``Page[Item]``), which takes its fields, not
        bytes, saying what to return instead, and an async function, which no reader or writer awaits: each failed
        every body as the server's, or reached the wire as a coroutine. A class that takes the bytes (``bytes``,
        ``int``) is a function of them, and is taken.
    """
    _refuse_coroutine(called, made)
    if not callable(made):
        msg = f"{called} returns {wanted} (got {named(made)})"
        raise TypeError(msg)
    if is_model_class(get_origin(made) or made):
        msg = f"{called} returns {wanted} (got {named(made)}, a model class, which takes its fields): {_NOT_THE_TYPE}"
        raise TypeError(msg)
    if (got := async_kind(made)) is not None:
        msg = f"{called} returns {wanted} (got {got}): {_SYNCHRONOUS}"
        raise TypeError(msg)


#: What a codec's ``decoder`` returns, as a refusal words it.
_DECODES: Final = "a function of the body's bytes"

#: The builtin classes whose call reads bytes as its value: ``bytes(b"42")`` and its views are ``b"42"``, and
#: ``int(b"42")`` is ``42`` and ``float(b"42")`` ``42.0``, the number the bytes spell, as a text codec reads one.
_READS_BYTES: Final = frozenset({bytes, bytearray, memoryview, int, float})


def _decoder[T](codec: Codec, type_: TypeForm[T], asked_by: str | None = None) -> Callable[[bytes], T]:
    """Return *codec*'s decoder for *type_*, refusing what is no synchronous function of the bytes (:func:`_built`).

    *asked_by* spells the call it is built for, which a flavor's refusal of a type's name says to write in.

    :raises TypeError: as :func:`_built` says, and for a builtin class, or one parametrized (``list[int]``), whose
        call does not read bytes as its value, which every body was handed to: ``str(b"{}")`` is ``"b'{}'"``,
        ``list(b"ab")`` is ``[97, 98]``. One that does (:data:`_READS_BYTES`) is taken.
    """
    token = _ASKED_BY.set(asked_by)
    try:
        decode = codec.decoder(type_)
    finally:
        _ASKED_BY.reset(token)
    called = f"{type(codec).__name__}.decoder({type_text(type_)})"
    _built(called, decode, _DECODES)
    kind = get_origin(decode) or decode
    if isinstance(kind, type) and kind.__module__ == "builtins" and kind not in _READS_BYTES:
        msg = (
            f"{called} returns {_DECODES} (got {named(decode)}, a builtin class whose call does not read the bytes as "
            f"its value): {_NOT_THE_TYPE}"
        )
        raise TypeError(msg)
    return decode


def _encoder[T](codec: Codec, type_: TypeForm[T], asked_by: str | None = None) -> Callable[[T], bytes]:
    """Return *codec*'s encoder for *type_*, as a function that refuses anything it writes but ``bytes``.

    *asked_by* spells the call it is built for, as :func:`_decoder`'s does.

    :raises TypeError: as :func:`_built` says, where it is built; and, from the function, for what the encoder wrote
        when it is not ``bytes``, naming the codec's ``encoder`` rather than the ``content=`` or ``empty=`` a writer
        and a reader fill from it, which the caller never wrote.
    """
    called = f"{type(codec).__name__}.encoder({type_text(type_)})"
    token = _ASKED_BY.set(asked_by)
    try:
        encode = codec.encoder(type_)
    finally:
        _ASKED_BY.reset(token)
    _built(called, encode, "a function writing a value as bytes")

    def _encode(value: T, /) -> bytes:
        content: object = encode(value)
        if not isinstance(content, bytes):
            msg = (
                f"{called} returned a function that encodes to {named(content)}, not bytes: a writer sends the "
                "encoded body as bytes"
            )
            raise TypeError(msg)
        return content

    return _encode


def _described(codec: Codec, error: Exception) -> str:
    """Return *codec*'s description of *error*, one of its ``errors``, bounded.

    :raises TypeError: marked as a reader's misuse, so a call raises it as it is, naming the codec's ``describe``, for
        one that raises, is async or returns anything but a ``str``: the codec's bug, never the body's. *error* is not
        chained, since it may quote the body; what ``describe`` raised is, without *error* as its context, so a
        traceback shows where it failed.
    """
    member = f"{type(codec).__name__}.describe()"
    try:
        text: object = codec.describe(error)
    except Exception as exc:  # whatever it raised, it described nothing
        exc.__suppress_context__ = True
        msg = (
            f"{member} raised {type(exc).__name__} describing {type(error).__name__}, one of its errors: it returns a "
            "message for each, a str"
        )
        raise reader_misuse(msg) from exc
    _refuse_coroutine(member, text)
    if not isinstance(text, str):
        msg = f"{member} returns a str, a message for one of its errors (got {named(text)})"
        raise reader_misuse(msg) from None
    return shorten(text)


def _translated[T](codec: Codec, decode: Callable[[bytes], T]) -> Callable[[bytes], T]:
    """Return *decode*, raising each of *codec*'s ``errors`` as a :class:`DecodeError` with its bounded description.

    A ``RecursionError``, which a parser such as msgspec raises for a body nested too deeply for its own stack, is a
    ``DecodeError`` too: ``nested too deeply``, which names no format, since a codec may read any. So is a
    ``UnicodeDecodeError``, which msgspec raises for a string that is not UTF-8, naming no byte. The library's
    error is not chained: it may quote the input, which a traceback or ``logger.exception`` would repeat. A
    ``describe`` that returns no message raises ``TypeError`` (:func:`_described`).
    """
    errors = codec.errors

    def _decode(content: bytes) -> T:
        try:
            return decode(content)
        except errors as exc:
            raise DecodeError(_described(codec, exc)) from None
        except RecursionError:
            raise DecodeError(NESTED_TOO_DEEPLY) from None
        except UnicodeDecodeError:
            raise DecodeError(_NOT_UTF8) from None

    return _decode


def decode_with[T](codec: Codec, content: bytes | str, type_: TypeForm[T]) -> T:
    """Decode *content* into the type expression *type_* with *codec*: for content that is not a whole response.

    A ``str``, such as a server-sent event's data, is read as the bytes it is in UTF-8.

    :raises TypeError: for a *codec* that is not a :class:`Codec`, or whose ``decoder`` or ``describe`` breaks the
        protocol, naming the member, and *content* that is neither ``bytes`` nor a ``str``.
    :raises DecodeError: for content *codec* finds malformed or of another type, or nested too deeply to parse, and
        for a ``str`` holding a lone surrogate, which no UTF-8 holds.
    """
    check_is_codec(codec)
    check_kind("content", content, (bytes, str), "bytes or a str, such as a response's content or an event's data")
    if isinstance(content, str):
        try:
            content = content.encode()
        except UnicodeEncodeError:
            # The error quotes the text, which may carry a credential.
            raise DecodeError(_LONE_SURROGATE) from None
    return _translated(codec, _decoder(codec, type_, "decode_with(..., {})"))(content)


def reader_for[T](
    codec: Codec,
    type_: TypeForm[T],
    *,
    allow_empty_body: bool = False,
    refuse: Callable[[T], RefusedError | None] | None = None,
) -> Reader[T]:
    """Build a reader that decodes the body into the type expression *type_* with *codec*.

    A body *codec* finds malformed or of another type raises :class:`~headgate.errors.DecodeError`, described by the
    codec. ``allow_empty_body`` reads an empty body as an empty array, as *codec* encodes one, for a list-shaped type
    whose provider answers "no data" with nothing; ``refuse`` runs on the decoded value, as on
    :func:`~headgate.body_reader`. The reader is named after *codec*'s class and *type_*:
    ``Reader(MsgspecCodec list[Order])``.

    :raises TypeError: for a *codec* that is not a :class:`Codec`, or whose ``decoder``, or ``encoder`` for
        ``allow_empty_body=True``, breaks the protocol, naming the member; an ``allow_empty_body`` that is not a
        ``bool``; and a ``refuse`` that cannot be called, is async, or cannot be called with the decoded value alone.
    """
    check_is_codec(codec)
    check_kind("allow_empty_body", allow_empty_body, bool, "a bool")
    empty = _encoder(codec, list[object])([]) if allow_empty_body else None
    decode = _translated(codec, _decoder(codec, type_, "reader_for(..., {})"))
    name = f"{type(codec).__name__} {type_text(type_)}"
    return _body_reader(decode if allow_empty_body else _empty_said(decode), empty=empty, refuse=refuse, name=name)


#: What a reader that does not allow an empty body says of one, which the codec described in its parser's words.
_EMPTY_BODY: Final = "the body is empty: allow_empty_body=True reads one as an empty list"


def _empty_said[T](decode: Callable[[bytes], T]) -> Callable[[bytes], T]:
    """Return *decode*, refusing an empty (or blank) body it refuses as :data:`_EMPTY_BODY`, saying what reads one."""

    def _decode(content: bytes) -> T:
        try:
            return decode(content)
        except DecodeError:
            if content.strip():
                raise
            raise DecodeError(_EMPTY_BODY) from None

    return _decode


def writer_for[T](codec: Codec, type_: TypeForm[T]) -> Writer[T]:
    """Build a writer that encodes a value of the type expression *type_* with *codec*, sent as its ``media_type``.

    The writer raises ``TypeError`` naming the codec's ``encoder`` for what it wrote when that is not ``bytes``.

    :raises TypeError: for a *codec* that is not a :class:`Codec`, or whose ``encoder`` breaks the protocol, naming it,
        and a ``media_type`` that is not a ``str``.
    :raises ValueError: for a ``media_type`` that is empty or blank, that no header can carry (a line break, a NUL, or
        a character outside ASCII), or that is not ``type/subtype``, with any parameters, as an ``EncodedBody`` and
        ``check_codec`` refuse it.
    """
    check_is_codec(codec)
    media_type = codec.media_type
    check_content_type(f"{type(codec).__name__}.media_type", media_type)
    encode = _encoder(codec, type_, "writer_for(..., {})")

    def _write(value: T, /) -> EncodedBody:
        return EncodedBody(encode(value), media_type)

    return _write


def refuse_type_name(flavor: str, verb: Literal["decode", "encode"], type_: object, *, call: str | None = None) -> None:
    """Refuse *type_*, given to the *flavor* codec to *verb*, when it is a type's name, a ``str``, or holds one.

    msgspec reads no name, and pydantic resolves one in its own module, not the caller's, so a model's name failed at
    the first body, outside the ``ClientError`` tree, while ``"int"`` read: both flavors refuse every name alike,
    wherever the type expression holds it (``list["Order"]``, ``Optional["Order"]``).

    :raises TypeError: naming the flavor and the name, and saying to write the type itself; for *type_* itself, in
        the call *call* spells, ``{}`` standing for the type: unless given, the call that asked the codec's member
        (``decode_with``, ``reader_for`` or ``writer_for``, :data:`_ASKED_BY`), else the type alone, for a member
        called as it is.
    """
    if isinstance(type_, str):
        spelled = (call or _ASKED_BY.get() or "{}").format(type_)
        msg = f"headgate.{flavor} cannot {verb} {type_!r}, a string: write the type itself, {spelled}, not its name"
        raise TypeError(msg)
    if (name := _type_name_in(type_)) is not None:
        msg = (
            f"headgate.{flavor} cannot {verb} {type_text(type_)}, which names a type with the string {name!r}: write "
            f"the type itself, {name}, not its name"
        )
        raise TypeError(msg)


def _type_name_in(type_: object) -> str | None:
    """Return the first type's name, a ``str`` or a ``ForwardRef``, the type expression *type_* holds, else ``None``.

    A ``Literal``'s values and an ``Annotated``'s metadata are values, not types, so they are not searched, and nor are
    a class's annotations, which its library resolves in the class's own module.
    """
    pending = [type_]
    while pending:
        node = pending.pop()
        if isinstance(node, str):
            return node
        if isinstance(node, ForwardRef):
            return node.__forward_arg__
        origin = get_origin(node)
        if origin is Annotated:
            pending.append(get_args(node)[0])
        elif origin is not Literal:
            pending.extend(get_args(node))
    return None


def drop_none(obj: object) -> object:
    """Return *obj* with every ``None``-valued key removed, walking nested dicts, lists and tuples.

    Every other value survives, so ``False``, ``0`` and ``""`` stay (unlike msgspec's ``omit_defaults``; like
    pydantic's ``exclude_none``). Insertion order is preserved. Tuples are walked because ``msgspec.to_builtins`` keeps
    a ``tuple`` field as a tuple, and the structs inside one have ``None`` fields like any other.
    """
    if isinstance(obj, dict):
        return {k: drop_none(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [drop_none(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(drop_none(v) for v in obj)
    return obj
