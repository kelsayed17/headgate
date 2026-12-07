# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""The check that refuses an option value of the wrong kind, naming what it got, and how it writes a type."""

import functools
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import is_dataclass
from typing import Any, Final, NewType, NoReturn, TypeAliasType, cast, get_origin, is_typeddict

import httpx2

__all__ = [
    "FRAMING",
    "HEADERS_WANTED",
    "NEVER_CREDENTIALS",
    "UNDECLARABLE",
    "BodyLengthError",
    "check_callable",
    "check_collection",
    "check_default_headers",
    "check_header_line",
    "check_header_name",
    "check_header_value",
    "check_headers",
    "check_int",
    "check_kind",
    "check_names",
    "check_not_letters",
    "check_number",
    "check_options",
    "check_status",
    "check_statuses",
    "check_str_mapping",
    "declared_length",
    "is_model_class",
    "is_type",
    "named",
    "option_text",
    "refuse_none",
    "refuse_pickle",
    "refuse_subclass",
    "refuse_undeclarable",
    "sealed",
    "sendable_header_value",
    "type_text",
]

#: In a type expression's ``repr``, a quoted string (group 1, kept) or a run of dotted prefixes (dropped): the module
#: and enclosing names before a class, ``<locals>`` included.
_QUALIFIERS: Final = re.compile(r"""('(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")|(?<![\w.])(?:[A-Za-z_]\w*\.|<locals>\.)+""")


def _is_type_expression(value: object) -> bool:
    """Return whether *value* is a type expression other than a plain class: ``list[Order]``, an alias, ``Any``."""
    return get_origin(value) is not None or isinstance(value, TypeAliasType | NewType) or value is Any


def is_type(value: object) -> bool:
    """Return whether *value* is a class or a type expression: a model given where its reader or writer goes."""
    return isinstance(value, type) or _is_type_expression(value)


def type_text(value: object) -> str:
    """Return the type expression or class *value* as written, without qualifiers: ``list[Order]``, ``Order``.

    A class is its ``__name__``. Any other expression is its ``repr`` with, outside quoted strings, every run of
    dotted prefixes dropped (module names, enclosing classes and functions, ``<locals>``), so ``Literal['a.b']`` keeps
    its string.
    """
    if isinstance(value, type) and not _is_type_expression(value):
        return value.__name__
    return _QUALIFIERS.sub(lambda match: match[1] or "", repr(value))


def callable_name(item: object) -> str:
    """Return what a refusal calls the callable *item*: its qualified name, its class's, or ``partial(<function>)``."""
    if isinstance(item, functools.partial):
        return f"partial({callable_name(item.func)})"
    name = getattr(item, "__qualname__", None)
    # An object that answers every attribute (``unittest.mock.call``) has a name that is no text.
    return name if isinstance(name, str) else type(item).__qualname__


def named(value: object) -> str:
    """Return what *value* is, for a refusal: ``the type list[Order]``, ``the class Order``, or its type's name."""
    if _is_type_expression(value):
        return f"the type {type_text(value)}"
    if isinstance(value, type):
        return f"the class {value.__name__}"
    return type(value).__name__


#: The class attributes that mark a model a codec builds from a body: a msgspec ``Struct``'s, a pydantic model's, an
#: attrs class's. A dataclass is told by ``dataclasses.is_dataclass``.
_MODEL_MARKS: Final = ("__struct_fields__", "__pydantic_fields__", "__attrs_attrs__")


def is_model_class(value: object) -> bool:
    """Return whether *value* is a model class: one that takes its fields, not a body's bytes.

    A dataclass, a ``NamedTuple``, a ``TypedDict``, a msgspec ``Struct``, a pydantic model and an attrs class are; where
    a function of the body goes, such a class is a codec's reader.
    """
    return isinstance(value, type) and (
        is_dataclass(value)
        or any(hasattr(value, mark) for mark in _MODEL_MARKS)
        or (issubclass(value, tuple) and hasattr(value, "_fields"))  # a NamedTuple
        or is_typeddict(value)
    )


def option_text(option: str) -> str:
    """Return how a refusal names *option*: a keyword as ``name=``, and anything else as written.

    A parameter a caller cannot write as a keyword is given as its call reads, ``Route(fragment)`` or
    ``reply(*replies)``, since ``fragment=`` would name a keyword the call does not take; a class attribute as
    ``Shop.refresh_margin``.
    """
    return f"{option}=" if option.isidentifier() else option


def refuse_subclass(cls: type, base: type, instead: str) -> NoReturn:
    """Refuse *cls*, a subclass of the final *base*, whose overrides nothing would call, saying what to write *instead*.

    For a value the stack reads by its fields: a method a subclass overrode would be accepted and never run, as ty
    reports a subclass of a ``@final`` class.

    :raises TypeError: always.
    """
    msg = f"{cls.__name__} cannot subclass {base.__name__}, which is final: {instead}"
    raise TypeError(msg)


#: The hook Python runs on a class's bases as a subclass of them is defined.
_SUBCLASS_HOOK: Final = "__init_subclass__"


def sealed[C: type](instead: str) -> Callable[[C], C]:
    """Return a class decorator that makes its class final at runtime, as ``typing.final`` above it does to ty.

    Defining a subclass of the class raises :func:`refuse_subclass`'s ``TypeError``, saying what to write *instead*.
    For a class headgate reads by its fields or holds as a handle, whose overrides nothing would call. It sets the
    class's ``__init_subclass__``, so it goes on a class that defines none, above ``@dataclass``, which may rebuild it.
    """

    def seal(cls: C) -> C:
        def refuse(subclass: type, **kwargs: object) -> None:
            del kwargs
            refuse_subclass(subclass, cls, instead)

        setattr(cls, _SUBCLASS_HOOK, classmethod(refuse))
        return cls

    return seal


def refuse_pickle(handle: object) -> NoReturn:
    """Refuse to pickle *handle*, live state its clients share within one process, which no other process could hold.

    :raises TypeError: always, naming the handle's class, where pickling would fail on the lock inside it.
    """
    msg = (
        f"a {type(handle).__name__} is live state its clients share within one process, so it cannot be pickled: "
        "build one in each process that uses it"
    )
    raise TypeError(msg)


def check_kind(option: str, value: object, kind: type | tuple[type, ...], wanted: str) -> None:
    """Refuse a *value* for *option* that is not a *kind*, such as a bare number where a value object goes.

    Such a value would otherwise pass construction and fail at the first request, far from where it was written.

    :raises TypeError: naming the option, what it takes (*wanted*) and what it got: ``the type <expression>`` for a
        type expression (``list[Order]``, ``Order | None``, a ``type`` alias, a ``NewType``, ``Any``), ``the class
        <name>`` for a class, and its type's name for anything else.
    """
    if not isinstance(value, kind):
        msg = f"{option_text(option)} takes {wanted} (got {named(value)})"
        raise TypeError(msg)


def refuse_none(option: str, value: object, wanted: str, left_out: str) -> None:
    """Refuse ``None`` for *option*, which cannot be off, saying what it takes (*wanted*) and what leaving it out does.

    ``None`` is a value only of an option that can be off, so a call's options and the client-wide ones refuse it in
    the same words where it cannot be.

    :raises TypeError: ``<option>= takes <wanted>; leave it out to <left_out> (got NoneType)``.
    """
    if value is None:
        # No kind at all, so check_kind refuses None in its own words.
        check_kind(option, None, (), f"{wanted}; leave it out to {left_out}")


def check_int(option: str, value: object, wanted: str) -> None:
    """Refuse a *value* for *option* that is not an ``int``, a ``bool`` included, which ``isinstance`` takes for one.

    :raises TypeError: naming the option, what it takes (*wanted*) and what it got.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        msg = f"{option_text(option)} takes {wanted} (got {named(value)})"
        raise TypeError(msg)


def check_number(option: str, value: object, wanted: str) -> None:
    """Refuse a *value* for *option* that is not an ``int`` or a ``float``, a ``bool`` included.

    A ``bool`` is an ``int`` to ``isinstance`` and to a type checker, so ``True`` would pass for one second or one
    request.

    :raises TypeError: naming the option, what it takes (*wanted*) and what it got.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        msg = f"{option_text(option)} takes {wanted} (got {named(value)})"
        raise TypeError(msg)


def check_str_mapping(option: str, value: object, wanted: str, *, any_values: bool = False) -> None:
    """Refuse a *value* for *option* that is not a mapping of ``str`` to ``str``: a list of pairs, above all.

    With *any_values*, only the keys must be ``str``: the values are checked by what reads them.

    :raises TypeError: naming the option, what it takes (*wanted*) and what it got: the value's type, a key that is not
        a ``str``, or a value that is not one under its key.
    """
    got = named(value) if not isinstance(value, Mapping) else _bad_entry(value, any_values=any_values)
    if got is not None:
        msg = f"{option_text(option)} takes {wanted} (got {got})"
        raise TypeError(msg)


def _bad_entry(mapping: Mapping[object, object], *, any_values: bool) -> str | None:
    """Return the first entry of *mapping* that is not ``str`` to ``str``, described, or ``None`` when all are."""
    for key, value in mapping.items():
        if not isinstance(key, str):
            return f"the key {key!r}, of type {type(key).__name__}"
        if not (any_values or isinstance(value, str)):
            return f"{type(value).__name__} under {key!r}"
    return None


#: What a ``headers=`` takes, for its refusals.
HEADERS_WANTED: Final = "a mapping of header names to str values, such as {'Accept-Language': 'en'}"

#: An HTTP token (RFC 9110, section 5.6.2), which a header's name is.
_TOKEN: Final = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")

#: What no header value may hold: a line break ends the header and starts another, and NUL ends it in C.
_LINE_BREAK: Final = re.compile("[\r\n\0]")


def check_header_name(option: str, name: str) -> None:
    """Refuse a header *name*, given in *option*, that is not an HTTP token: a space, a colon or a line break in it.

    :raises ValueError: naming the option and the name.
    """
    if not _TOKEN.fullmatch(name):
        msg = (
            f"{option_text(option)} takes header names that are HTTP tokens, of letters, digits and "
            f"!#$%&'*+-.^_`|~ (got {name!r})"
        )
        raise ValueError(msg)


def check_headers(option: str, value: object) -> None:
    """Refuse *value*, given as the headers *option*, unless it maps header names to ``str`` values a request can carry.

    A transport that writes each header as given (curl does) would end a header at a line break in its value or name,
    and send what follows as a header the caller never wrote. An ``httpx2.Headers`` holds bytes, which go out as
    given, as httpx2 writes them, so a value outside ASCII given as bytes (UTF-8, say) is the caller's encoding.

    :raises TypeError: as :func:`check_str_mapping` does: for pairs, and a name or value that is not a ``str``.
    :raises ValueError: for a name that is not an HTTP token, and a value holding CR, LF or NUL, naming the header but
        not the value, which may be a secret; and for a ``str`` value outside ASCII, as :func:`check_header_value`.
    """
    check_str_mapping(option, value, HEADERS_WANTED)
    if isinstance(value, httpx2.Headers):
        for raw_name, raw_value in value.raw:
            # Latin-1 maps each byte to one character, so a line break reads as one.
            name = raw_name.decode("latin-1")
            check_header_name(option, name)
            check_header_line(option, raw_value.decode("latin-1"), name)
        return
    for name, text in cast("Mapping[str, str]", value).items():
        check_header_name(option, name)
        check_header_value(option, text, name)


def sendable_header_value(value: str) -> bool:
    """Return whether *value* can go in a request's header: ASCII, as httpx2 writes a ``str``, with no line break."""
    return value.isascii() and _LINE_BREAK.search(value) is None


def check_header_line(option: str, value: str, header: str) -> None:
    """Refuse *value*, sent as the header *header* by *option*, when it holds CR, LF or NUL, which no header can carry.

    :raises ValueError: naming the option and the header but not the value, which may be a secret: a line break would
        end the header there, and send what follows as a header the caller never wrote.
    """
    if _LINE_BREAK.search(value):
        msg = (
            f"{option_text(option)} takes header values with no CR, LF or NUL (got one under {header!r}): a line "
            "break would end the header there, and send the rest as another"
        )
        raise ValueError(msg)


def check_header_value(option: str, value: str, header: str) -> None:
    """Refuse *value*, sent as the header *header* by *option*, unless a request can carry it: ASCII, no CR, LF or NUL.

    :raises ValueError: naming the option and the header but not the value, which may be a secret: a line break would
        end the header there, and send what follows as a header the caller never wrote; httpx2 writes a ``str`` value
        as ASCII, and a character outside it failed the call that sent it, with the value in the error.
    """
    check_header_line(option, value, header)
    if not value.isascii():
        msg = (
            f"{option_text(option)} takes header values in ASCII, as httpx2 writes them (got a character outside ASCII "
            f"under {header!r}): encode the value as the API asks, percent-encoded say"
        )
        raise ValueError(msg)


def check_default_headers(option: str, value: object) -> None:
    """Refuse *value*, given as the default headers *option*, unless it maps each header name, once, to a ``str``.

    Default headers are merged by name, a call's own replacing them, so a set of them names each header once. Merged,
    one named twice, by two lines of an ``httpx2.Headers`` or by keys that differ only in case, becomes one line of
    its values joined with ``", "``, or one of them alone: neither is what was written, and a server reads
    ``Cookie: a=1, b=2`` as the one cookie ``a``, since a cookie's pairs are joined with ``"; "``.

    They are kept as text, so an ``httpx2.Headers`` value outside ASCII is refused here too: a call's own
    ``headers=`` sends one's bytes as given.

    :raises TypeError: as :func:`check_headers` does.
    :raises ValueError: as :func:`check_headers` does, for a value outside ASCII given as bytes, and for a header
        named more than once, compared case-insensitively, naming it.
    """
    check_headers(option, value)
    if isinstance(value, httpx2.Headers):
        for raw_name, raw_value in value.raw:
            if not raw_value.isascii():
                msg = (
                    f"{option_text(option)} takes header values in ASCII, which it keeps as text (got bytes outside "
                    f"ASCII under {raw_name.decode('latin-1')!r}): a call's headers= sends an httpx2.Headers' bytes "
                    "as given"
                )
                raise ValueError(msg)
    lines = value.multi_items() if isinstance(value, httpx2.Headers) else cast("Mapping[str, str]", value).items()
    seen: set[str] = set()
    for name in (name.lower() for name, _ in lines):
        if name in seen:
            msg = (
                f"{option_text(option)} takes each header once (got {name!r} more than once): give it once, its "
                "values joined in one string, with '; ' between a cookie's pairs and ', ' between a list header's "
                "values"
            )
            raise ValueError(msg)
        seen.add(name)


#: The status range RFC 9110 defines.
_STATUSES: Final = range(100, 600)


def check_statuses(option: str, value: object, wanted: str) -> None:
    """Refuse a *value* for *option* that is not a collection of HTTP statuses: ``int`` s from 100 to 599.

    :raises TypeError: for a value that is not a collection (a bare ``str``, a one-shot iterator), or holds anything
        but an ``int`` (a ``bool``, or ``"500"``, which no response's status equals), naming the option and the entry.
    :raises ValueError: for an ``int`` outside 100-599, which no response has.
    """
    check_collection(option, value, wanted)
    for status in cast("Collection[object]", value):
        if isinstance(status, bool) or not isinstance(status, int):
            msg = f"{option_text(option)} takes {wanted} (got {named(status)} {status!r} among them)"
            raise TypeError(msg)
        if status not in _STATUSES:
            msg = f"{option_text(option)} takes HTTP statuses, 100 to 599 (got {status})"
            raise ValueError(msg)


def check_status(option: str, value: object, wanted: str) -> None:
    """Refuse a *value* for *option* that is not one HTTP status: an ``int`` from 100 to 599.

    :raises TypeError: for a value that is not an ``int``, a ``bool`` included, naming the option and *wanted*.
    :raises ValueError: for an ``int`` outside 100-599, which no response has.
    """
    check_int(option, value, wanted)
    if value not in _STATUSES:
        msg = f"{option_text(option)} takes an HTTP status, 100 to 599 (got {value})"
        raise ValueError(msg)


def check_callable(option: str, value: object, wanted: str) -> None:
    """Refuse a *value* for *option* that cannot be called, such as a string where a function goes.

    :raises TypeError: naming the option, what it takes (*wanted*) and what it got.
    """
    if not callable(value):
        msg = f"{option_text(option)} takes {wanted} (got {named(value)})"
        raise TypeError(msg)


def check_collection(option: str, value: object, wanted: str) -> None:
    """Refuse a *value* for *option* that is not a collection: a bare ``str`` above all, and a one-shot iterator.

    A ``str`` would be read one character at a time, and reading an iterator to check it would empty it.

    :raises TypeError: naming the option, what it takes (*wanted*) and what it got.
    """
    if isinstance(value, str | bytes) or not isinstance(value, Collection):
        msg = f"{option_text(option)} takes {wanted} (got {named(value)})"
        raise TypeError(msg)


def check_names(option: str, value: object, wanted: str, *, kind: type | tuple[type, ...] = str) -> None:
    """Refuse a *value* for *option* that is not a collection of names (``str``, or *kind*), a bare ``str`` above all.

    A ``str`` would be read as one name per character, and reading an iterator to check it would empty it.

    :raises TypeError: naming the option, what it takes (*wanted*) and what it got: the value, or the kind of an entry
        that is not a *kind*, never the entry itself, which may hold a secret (a trusted origin's password).
    """
    check_collection(option, value, wanted)
    for name in cast("Collection[object]", value):
        if not isinstance(name, kind):
            msg = f"{option_text(option)} takes {wanted} (got {named(name)} among them)"
            raise TypeError(msg)


#: The headers that name the client, the body or the format it wants, never a caller: a client sends them to every
#: origin. Lower case.
NEVER_CREDENTIALS: Final = frozenset({"user-agent", "content-type", "accept", "accept-encoding", "accept-language"})

#: The headers that frame a request, which httpx2 sets before any auth runs: ``Host`` and ``Connection`` on every
#: request, ``Content-Length`` or ``Transfer-Encoding`` on one with a body. No hook sets or changes them. Lower case.
FRAMING: Final = frozenset({"host", "connection", "content-length", "transfer-encoding"})

#: The headers no auth or middleware may declare a credential: those that are never one, and those that frame a
#: request. A guard never withholds either kind. Lower case.
UNDECLARABLE: Final = NEVER_CREDENTIALS | FRAMING


class BodyLengthError(httpx2.LocalProtocolError):
    """A request whose body is not the length its ``Content-Length`` states, refused before the server takes it.

    A server that reads the stated length takes what follows as the start of the next request on the connection.
    """


def declared_length(request: httpx2.Request) -> int | None:
    """Return the body length *request*'s ``Content-Length`` states, or ``None`` when it states none, or no one length.

    Each value is decimal digits, and the header may be given more than once, or as a list, with one length, as HTTP
    allows and h11 reads it.
    """
    values = [part.strip() for value in request.headers.get_list("content-length") for part in value.split(",")]
    if not values or not all(value.isascii() and value.isdecimal() for value in values):
        return None
    lengths = {int(value) for value in values}
    return lengths.pop() if len(lengths) == 1 else None


def refuse_undeclarable(where: str, names: Collection[str]) -> None:
    """Refuse declared credential header *names* that are among :data:`UNDECLARABLE`, naming *where*.

    A request already carries a header that frames it when an auth runs, so declared, it made those requests look
    signed by their caller: a ``SigningAuth`` signed none of them. And a header that is never a credential, declared,
    was dropped from what the cache compares, so requests that differed only in it were served one entry.

    :raises ValueError: naming *where*, the headers, and what to write instead.
    """
    if named := sorted({name.lower() for name in names} & UNDECLARABLE):
        msg = (
            f"{where} declares {', '.join(named)}, which names the client, the body or the format it wants, or frames "
            "the request, never a credential: declare only what carries one (a hook may set User-Agent, Content-Type "
            "or an Accept header without declaring it, and a fixed value goes in HttpOptions(headers=...) or a "
            "call's headers=, a User-Agent in HttpOptions(user_agent=...))"
        )
        raise ValueError(msg)


def check_not_letters(where: str, names: Collection[str]) -> None:
    """Refuse credential *names* that are all one character long: one name split into its letters, or a lone letter.

    ``frozenset("X-Api-Key")`` is a ``frozenset[str]`` of eight letters, so it type-checks and withholds no real header.
    No real header or query credential is one character long, so a non-empty set of nothing else is that mistake, or
    a name cut short. *where* names a declaration; one that ends in ``params`` is shown a query parameter's spelling.

    :raises TypeError: naming *where*, the names, and the spelling to write.
    """
    if not (names and all(len(name) == 1 for name in names)):
        return
    example = "api_key" if where.rstrip("=)").endswith("params") else "X-Api-Key"
    if len(names) == 1:
        (name,) = names
        msg = (
            f"{where} names only {name!r}, one character long, which no header or query credential is: write the "
            f"whole name, such as frozenset({{{example!r}}})"
        )
    else:
        msg = (
            f"{where} holds only one-character names ({', '.join(sorted(names))}), as frozenset({example!r}) does, "
            f"which splits a name into its letters: write frozenset({{{example!r}}})"
        )
    raise TypeError(msg)


def check_options(
    where: str, options: Mapping[str, object], allowed: frozenset[str], hints: Mapping[str, str] | None = None
) -> None:
    """Refuse a keyword *where* does not take, as a function with that signature would.

    :raises TypeError: naming the first such keyword in sorted order, and what to write instead when *hints* says.
    """
    if unknown := options.keys() - allowed:
        name = min(unknown)
        msg = f"{where}() got an unexpected keyword argument {name!r}"
        if hints is not None and (hint := hints.get(name)) is not None:
            msg = f"{msg}: {hint}"
        raise TypeError(msg)
