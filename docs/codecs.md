# Codecs

headgate's core imports no serialization library. A **codec** is the one interface between them: how a library reads
bytes into a type and writes a value back. headgate ships two, and any other library plugs in the same way.

## The codecs headgate ships

| Codec | Reads into | Install |
| --- | --- | --- |
| `headgate.msgspec` | `msgspec.Struct` and any msgspec type | `pip install 'headgate[msgspec]'` |
| `headgate.pydantic` | `pydantic.BaseModel` and any pydantic type | `pip install 'headgate[pydantic]'` |

`pip install headgate` alone brings neither. Each module has the same shortcuts, so switching is changing one import:

<!-- docs-test: run -->
```python
from headgate.msgspec import decode, reader, to_builtins, writer

ORDER = reader(Order)  # a reader, for expect=
NEW_ORDER = writer(NewOrder)  # a writer, for body=
```

Both decode strictly (a field that changes type on the wire fails rather than being coerced), ignore fields the type
does not declare, and describe a failure without repeating the body. A message keeps the path to the failure and the
names the type declares, and leaves out anything the body chose: a key of a `dict[str, int]`, an unknown enum value or
tag, an unknown field's name. msgspec drops it (`Invalid enum value - at $.status`; a dict key shows as `$[...]` in the
path), and pydantic shows `[...]` in its place. The library's own error, which may quote the body, is not chained to
the `DecodeError`, so a traceback or `logger.exception` cannot repeat it either. Each module's `CODEC` is the codec
itself, for the functions below.

Each also refuses, with `TypeError` where the reader or writer is built, a type it cannot decode or encode:
`headgate.msgspec.reader` of a pydantic model points to `headgate.pydantic.reader` (and a writer to its `writer`),
either flavor names a plain class it has no way to build, and both refuse a type's name, a string such as
`reader("Order")`, wherever the type expression holds one (`reader(list["Order"])`), saying to write the type itself,
in the call that was made: `reader(Order)`, or `reader_for(..., Order)` for a reader built on their `CODEC`;
a `Literal`'s strings and an `Annotated`'s string metadata are values, and are taken. A writer given a value of a
class its library cannot encode raises
`TypeError` naming the writer and the class, in either flavor, with the library's error chained, as `to_builtins` names
a class it cannot convert; a failure that names no class, such as a serializer of your own that raises, is raised as
the library raised it.

## Any codec, the same way

Three functions work on any codec, the two above included:

- `reader_for(codec, Type, *, allow_empty_body=False, refuse=None)` builds a reader for `expect=`;
- `writer_for(codec, Type)` builds a writer for `body=`, sent under the codec's media type;
- `decode_with(codec, content, Type)` decodes content that is not a whole response, such as a document nested in
  another, or a server-sent event's data: `bytes`, or a `str`, read as its UTF-8 bytes.

A body the codec cannot read raises `DecodeError`, which a call raises as `ResponseParseError` with the codec's
description of what was wrong. A body nested too deeply for the library's parser is refused the same way, and
every codec describes it as `nested too deeply`. A library's own validation error never escapes the `ClientError` tree.

## Bringing your own library

A codec is any object with five members, the `Codec` protocol:

| Member | What it is |
| --- | --- |
| `media_type` | what its bytes are: the `Content-Type` a writer sends, so text a header can carry |
| `errors` | what it raises for malformed or mistyped bytes, as `except` takes it, turned into `DecodeError` |
| `decoder(Type)` | a function reading bytes into `Type`, built once per type; `TypeError` for a type it cannot decode |
| `encoder(Type)` | a function writing a value of `Type` as `bytes`, built once per type |
| `describe(error)` | a message for one of `errors`, a `str` that never quotes the input, which may hold a credential |

The protocol is runtime-checkable: `isinstance(value, Codec)` asks whether a value has the five members, and
`reader_for`, `writer_for`, `decode_with` and `check_codec` raise `TypeError` naming `codec=` for one that lacks any.
A reader catches the codec's `errors` with `except`, so they raise it too, naming them, for what `except` does not take:
a list (write a tuple), or anything but exception classes, such as a name or a class that is no exception. One
exception class alone is taken, as `except` takes it.

Every member, and every function `decoder` and `encoder` build, is synchronous: readers and writers call them and never
await. A member that breaks the protocol raises `TypeError` naming it as it was called, such as
`MyCodec.decoder(list[Order])`, never `ResponseParseError` or an option you did not write:

- a `decoder` or an `encoder` that is async, returns no function (a forgotten `return`, or a model class in its place,
  such as the one it was asked for, which takes its fields, not bytes: return the function the library builds for the
  type) or returns an async one, where the reader or the writer is built. So is a `decoder` that returns a builtin
  class whose call does not read bytes as its value: `str(b"{}")` is `"b'{}'"`, `list(b"ab")` is `[97, 98]`, and
  `bool`, `dict`, `tuple` and the rest misread them too. A builtin class whose call does read them, `bytes`,
  `bytearray` and `memoryview`, and `int` and `float`, which read the number the bytes spell (`int(b"42")` is `42`),
  is a function of them, and is taken;
- a `media_type` that is not a `str`, where the writer is built and in `check_codec`, or `ValueError` there for one
  that is empty, is not `type/subtype` (parameters may follow), or holds a line break, a NUL or a character outside
  ASCII, its parameters included, as an `EncodedBody` refuses such a `content_type`;
- an encoder's function that writes anything but `bytes`, text included, when the writer is called;
- a `describe` that raises, or returns anything but a `str`, at the first error it describes, which a call raises as it
  is. What it raised is chained, so the traceback shows where it failed, but not the codec's error it was describing,
  which may quote the body.

A codec handles the built-in containers too, `dict`, `list` and the scalars inside them, besides its own record
types: `reader_for(..., allow_empty_body=True)` encodes an empty `list[object]` when it builds the reader, and
`check_codec` writes and reads `dict[str, int]` and `dict[str, str]`.

A codec that differs from a flavor's in one member, a media type of its own or an error type, may subclass the
flavor's codec, `MsgspecCodec` or `PydanticCodec`, and override that member: a reader and a writer call a codec through
its five members, so the override is what runs.

cattrs over orjson, for example. cattrs builds a scalar by calling its type, so `int("1")` would read a numeric string
as a number: the codec registers hooks that take a scalar only as itself, which is the strictness headgate's codecs
keep. A type cattrs has no hook for raises `TypeError` where the decoder is built:

<!-- docs-test: run -->
```python
from collections.abc import Callable
from dataclasses import dataclass
from typing import cast

import cattrs
import orjson
from typing_extensions import TypeForm

from headgate import reader_for, writer_for

converter = cattrs.Converter(forbid_extra_keys=False)


def _exactly[T](kind: type[T]) -> Callable[[object, object], T]:
    """Return a hook taking a value of *kind* as it is, and refusing any other: no coercion."""

    def structure(value: object, _: object) -> T:
        if type(value) is kind:  # exactly the class: a bool is not taken for an int, nor an int for a float
            return cast("T", value)
        msg = f"expected {kind.__name__}"
        raise ValueError(msg)

    return structure


for scalar in (int, float, str, bool):
    converter.register_structure_hook(scalar, _exactly(scalar))


class CattrsJson:
    """attrs classes and dataclasses, structured by cattrs, as JSON through orjson."""

    media_type = "application/json"
    # orjson's JSONDecodeError is a ValueError, as the hooks' refusal is.
    errors = (cattrs.BaseValidationError, ValueError)

    def decoder[T](self, type_: TypeForm[T], /) -> Callable[[bytes], T]:
        try:
            structure = converter.get_structure_hook(type_)
        except cattrs.errors.StructureHandlerNotFoundError:
            msg = f"cattrs cannot structure {type_!r}: register a structure hook for it"
            raise TypeError(msg) from None

        def decode(content: bytes) -> T:
            # cattrs and orjson are untyped: the hook structures into exactly the type it was fetched for.
            return cast("T", structure(orjson.loads(content), type_))

        return decode

    def encoder[T](self, type_: TypeForm[T], /) -> Callable[[T], bytes]:
        return lambda value: orjson.dumps(converter.unstructure(value, type_))

    def describe(self, error: Exception, /) -> str:
        # The exception's type names the problem; describing only that keeps every value out of the message.
        return type(error).__name__


@dataclass(frozen=True)
class Invoice:
    number: str
    total: int


CODEC = CattrsJson()
INVOICE = reader_for(CODEC, Invoice)
NEW_INVOICE = writer_for(CODEC, Invoice)
```

`TypeForm`, the type of a type expression such as `list[Order]`, comes from `typing_extensions`, which headgate
depends on.

A writer is a function of a value returning an `EncodedBody`: the bytes and the `Content-Type` they are sent with,
`application/json` unless it names another. `EncodedBody` raises `ValueError` where it is built for a `content_type`
that is empty or blank, that no header can carry, or that is not `type/subtype` (`"json"`), as a codec's `media_type`
is refused. A body written without a codec is a plain function of that shape:

<!-- docs-test: run -->
```python
import json

from headgate import EncodedBody


def write_order(order: dict[str, object]) -> EncodedBody:
    return EncodedBody(json.dumps(order).encode())
```

A format other than JSON is the same five members with another `media_type`: a msgpack codec says
`"application/msgpack"`, and its writers send that. To read only that type back, declare it on the call's `Expect`:
`Expect(ORDER, accept="application/msgpack")`.

## The promises, checked

`headgate.testing.check_codec` holds a codec to the promises the built-in ones keep, so a codec of your own behaves
like them. Call it from your tests; `record=` is a record type of the codec's own kind holding one field, `value: int`:

<!-- docs-test: run -->
```python
from dataclasses import dataclass

from headgate.testing import check_codec


@dataclass(frozen=True)
class Reading:
    value: int  # the one field check_codec's record= asks for


def test_the_codec_keeps_headgates_promises() -> None:
    check_codec(CODEC, record=Reading)
```

It raises `AssertionError` naming the first promise broken:

- a value it writes reads back equal;
- `decoder()` raises `TypeError` for a class it cannot decode, so a reader of a type the codec does not support fails
  where it is built, not at its first body as an unreadable response;
- a string where an `int` is declared is refused, not coerced;
- a body cut short at its middle is refused, so a codec whose bodies end in a newline passes;
- each refusal raises one of `errors`, and neither its description nor its traceback (chained errors included)
  repeats the input, whether a value or a key;
- with `record=`: a field the record does not declare is ignored, since providers add fields without notice, while a
  record whose `value` is a numeric string, `{"value": "1"}`, and an array where the record is declared are refused
  with one of `errors`, so a codec strict for the built-in containers cannot build its records unchecked.

A member that breaks the protocol, as listed [above](#bringing-your-own-library), raises the `TypeError` a reader or a
writer of the codec raises, naming it: an encoder that writes text fails here, though a decode reads text as its UTF-8
bytes. A `media_type` a writer refuses raises the writer's `ValueError`, and a `record=` the codec refuses its
`TypeError`, a type's name told to write `check_codec(..., record=Reading)`. Every body it reads is one the codec wrote
itself, so the check works for any format.
