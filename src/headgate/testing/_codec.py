# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""A conformance check for a :class:`~headgate.Codec`: the promises headgate's own codecs keep, asked of any other.

Every body it reads is one the codec itself wrote, so the check works for any format, JSON or not. It needs only the
type expressions every serialization library reads (``dict[str, int]``, ``dict[str, str]``), plus, for the
unknown-field promise, a record type of the codec's own kind.
"""

import traceback
from typing import Final

from typing_extensions import TypeForm

from headgate._codec import MEDIA_TYPE, Codec, _encoder, check_is_codec, decode_with
from headgate._core import check_kind
from headgate._failures import is_reader_misuse
from headgate.errors import DecodeError

__all__ = ["check_codec"]

#: A string no codec's message may repeat, whether a body holds it as a value or as a key: either might be a credential.
_PLANTED: Final = "hg-secret-0b7f3a9c"


def _refused(codec: Codec, content: bytes, type_: TypeForm[object], what: str) -> DecodeError:
    """Return the :class:`DecodeError` *codec* raises reading *content* as *type_*, or fail saying it took *what*."""
    try:
        value = decode_with(codec, content, type_)
    except DecodeError as exc:
        return exc
    except Exception as exc:
        if is_reader_misuse(exc):  # a describe() that returned no message: the TypeError names it
            raise
        msg = (
            f"{type(codec).__name__} raised {type(exc).__name__} for {what}, which is not one of its errors "
            f"{[error.__name__ for error in _listed(codec.errors)]}: a call would raise it outside the ClientError tree"
        )
        raise AssertionError(msg) from exc
    msg = f"{type(codec).__name__} accepted {what} as {value!r}: it must refuse it"
    raise AssertionError(msg)


class _Opaque:
    """A class no serialization library can build from bytes: no fields, no schema, no hook."""


def _refuses_unknown_classes(codec: Codec) -> None:
    """Fail unless building *codec*'s decoder for a class it cannot decode raises ``TypeError``."""
    try:
        codec.decoder(_Opaque)
    except TypeError:
        return
    msg = (
        f"{type(codec).__name__} built a decoder for a class it cannot decode, so a reader of it would blame every "
        "body on the server: its decoder() must raise TypeError for a type it does not support"
    )
    raise AssertionError(msg)


def check_codec(codec: Codec, *, record: TypeForm[object] | None = None) -> None:
    """Check that *codec* keeps the promises headgate's own codecs keep; raise ``AssertionError`` at the first broken.

    * its ``media_type`` is a media type;
    * a value it writes reads back equal;
    * building a decoder for a class it cannot decode (a plain class with no fields) raises ``TypeError``, so a reader
      of a type the codec does not support fails where it is built, not at its first body as an unreadable response;
    * a value of the wrong type is refused, not coerced: a string where an ``int`` is declared, even ``"1"``;
    * malformed bytes (a body cut short at its middle, so a final delimiter is not all that is lost) are refused;
    * each refusal raises one of its ``errors``, so a call raises it as ``ResponseParseError``, and neither its
      description nor its traceback (what ``logger.exception`` logs, chained errors included) repeats the input, a
      value or a key, which may carry a credential;
    * with *record*, a type of the codec's own kind holding one field ``value: int``, a field the type does not declare
      is ignored, since providers add fields without notice, while a record whose ``value`` is a numeric string and
      an array where the record is declared are refused, each with one of its ``errors``: a codec strict for the
      built-in containers may still build its records unchecked.

    Call it from a test of the codec: ``check_codec(MY_CODEC, record=Row)``.

    :raises TypeError: for a *codec* that is not a :class:`~headgate.Codec`, missing one of its members, and for a
        member that breaks the protocol, naming it, as a reader or a writer of the codec raises it: a ``media_type``
        that is not a ``str``, a ``decoder`` or an ``encoder`` that is async or returns no synchronous function, an
        encoder's function that writes anything but ``bytes``, and a ``describe`` that raises or returns anything but a
        ``str``.
    """
    check_is_codec(codec)
    name = type(codec).__name__
    check_kind(f"{name}.media_type", codec.media_type, str, "a media type, such as 'application/json'")
    if not MEDIA_TYPE.fullmatch(codec.media_type):
        msg = f"{name}.media_type {codec.media_type!r} is not a media type, such as 'application/json'"
        raise AssertionError(msg)

    # First, so a decoder() or an encoder() that breaks the protocol is named as such, for a type the codec reads.
    counts = _encoder(codec, dict[str, int])({"a": 1})
    if (read := decode_with(codec, counts, dict[str, int])) != {"a": 1}:
        msg = f"{name} wrote {{'a': 1}} and read back {read!r}"
        raise AssertionError(msg)
    _refuses_unknown_classes(codec)

    for planted in ({"a": _PLANTED}, {_PLANTED: "a"}):
        mistyped = _encoder(codec, dict[str, str])(planted)
        refusal = _refused(codec, mistyped, dict[str, int], "a string where an int is declared")
        if _PLANTED in str(refusal):
            msg = f"{name}.describe() repeats the input ({str(refusal)!r}): a body's value or key may be a credential"
            raise AssertionError(msg)
        if _PLANTED in "".join(traceback.format_exception(refusal)):
            msg = (
                f"{name}'s refusal repeats the input in its traceback: the DecodeError chains an error that quotes "
                "it, which logger.exception would log"
            )
            raise AssertionError(msg)

    numeric = _encoder(codec, dict[str, str])({"a": "1"})
    _refused(codec, numeric, dict[str, int], "a numeric string where an int is declared")

    _refused(codec, counts[: len(counts) // 2], dict[str, int], "a cut-short body")

    if record is not None:
        extra = _encoder(codec, dict[str, object])({"value": 1, "added_by_the_provider": "x"})
        try:
            decoded = decode_with(codec, extra, record)
        except DecodeError as exc:
            msg = f"{name} refused a body with a field {record!r} does not declare: it must ignore it"
            raise AssertionError(msg) from exc
        if getattr(decoded, "value", None) != 1:
            msg = f"{name} read {decoded!r} from a body with a field {record!r} does not declare: it must ignore it"
            raise AssertionError(msg)
        mistyped = _encoder(codec, dict[str, str])({"value": "1"})
        _refused(codec, mistyped, record, "a record whose int field holds a numeric string")
        array = _encoder(codec, list[dict[str, int]])([{"value": 1}])
        _refused(codec, array, record, "an array where a record is declared")


def _listed(errors: type[Exception] | tuple[type[Exception], ...]) -> tuple[type[Exception], ...]:
    """Return a codec's *errors* as a tuple: one class, as ``except`` takes it, or a tuple of them."""
    return errors if isinstance(errors, tuple) else (errors,)
