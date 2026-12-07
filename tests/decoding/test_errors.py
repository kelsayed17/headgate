# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""The ``ClientError`` tree: the distribution's public failure contract, including its shape and its pickling."""

from __future__ import annotations

import copy
import inspect
import pickle
from typing import TYPE_CHECKING

import pytest

from headgate import AuthError, ClientError, ClientTimeoutError, RateLimitError, TransportError, UpstreamStatusError
from headgate.errors import Problem, ResponseParseError

if TYPE_CHECKING:
    from collections.abc import Callable

_UNAVAILABLE = 503
_OK = 200
_TOO_MANY = 429
_FOUND = 302


def test_hierarchy() -> None:
    """Pin the tree a boundary handler maps to responses."""
    assert issubclass(TransportError, ClientError)
    assert issubclass(ClientTimeoutError, TransportError)
    assert issubclass(UpstreamStatusError, ClientError)
    assert issubclass(RateLimitError, UpstreamStatusError)
    assert issubclass(AuthError, UpstreamStatusError)
    assert issubclass(ResponseParseError, ClientError)


def test_status_error_carries_status_code() -> None:
    """Carry the status and the source, and name the status in the message."""
    err = UpstreamStatusError("boom", status_code=_UNAVAILABLE, source="ExampleClient")
    assert err.status_code == _UNAVAILABLE
    assert err.source == "ExampleClient"
    assert str(err) == f"[ExampleClient] boom (status={_UNAVAILABLE})"


def test_every_status_error_carries_the_status_the_wire_sent() -> None:
    """Pin no status on any subclass: a quota refusal can arrive inside a 200 body."""
    assert RateLimitError("quota spent", status_code=_OK, source="X").status_code == _OK
    assert RateLimitError("slow down", status_code=_TOO_MANY, source="X").status_code == _TOO_MANY
    assert AuthError("key rejected", status_code=_FOUND, source="X").status_code == _FOUND


@pytest.mark.parametrize("cls", [UpstreamStatusError, RateLimitError, AuthError])
def test_the_status_is_required_on_every_subclass(cls: type[UpstreamStatusError]) -> None:
    """Require ``status_code`` as a keyword with no default, so no subclass can invent a status."""
    status_code = inspect.signature(cls).parameters["status_code"]
    assert status_code.kind is inspect.Parameter.KEYWORD_ONLY
    assert status_code.default is inspect.Parameter.empty


def test_a_status_error_carries_the_providers_own_code() -> None:
    """Name the provider's code beside the status, and leave it out when there is none."""
    err = RateLimitError("rate limit", status_code=_OK, code="50011", source="ExampleClient")
    assert err.code == "50011"
    assert "(status=200, code=50011)" in str(err)
    plain = UpstreamStatusError("boom", status_code=_UNAVAILABLE, source="X")
    assert plain.code is None
    assert "(status=503)" in str(plain)


def test_an_empty_code_is_not_the_same_as_no_code() -> None:
    """Name ``code=""`` in the message, since ``.code`` carries it, unlike ``code=None``."""
    err = UpstreamStatusError("boom", status_code=_OK, code="", source="X")
    assert err.code == ""
    assert "(status=200, code=)" in str(err)


def test_a_body_snippet_is_folded_into_the_message() -> None:
    """Append the body snippet, and append nothing for a missing or empty one."""
    assert str(UpstreamStatusError("boom", status_code=_OK, body="the reason")) == "boom (status=200) — the reason"
    assert str(UpstreamStatusError("boom", status_code=_OK, body="")) == "boom (status=200)"
    assert str(UpstreamStatusError("boom", status_code=_OK)) == "boom (status=200)"


def test_the_body_snippet_is_kept() -> None:
    """Keep the snippet ``body=`` gave as ``body``, ``None`` when it gave none."""
    assert UpstreamStatusError("boom", status_code=_OK, body="the reason").body == "the reason"
    assert UpstreamStatusError("boom", status_code=_OK).body is None


@pytest.mark.parametrize("body", ["", "   ", "\t\n"], ids=["empty", "spaces", "whitespace"])
def test_a_blank_body_is_none(body: str) -> None:
    """Keep a blank body as ``None``, as ``body`` says, and end the message without it.

    ``UpstreamStatusError(body="   ").body`` was ``"   "``, and the message ended with a bare `` —    ``.
    """
    error = UpstreamStatusError("boom", status_code=_OK, body=body)

    assert error.body is None
    assert str(error) == "boom (status=200)"


def test_a_problem_detail_names_its_title_and_detail_in_place_of_the_body() -> None:
    """End the message with the problem's title and detail rather than the body, which ``body`` keeps."""
    problem = Problem(title="Out of credit.", detail="Your balance is 30,\n but that costs 50.")
    error = UpstreamStatusError("boom", status_code=403, body='{"title": "Out of credit."}', problem=problem)

    assert str(error) == "boom (status=403) — Out of credit.: Your balance is 30, but that costs 50."
    assert error.body == '{"title": "Out of credit."}'


@pytest.mark.parametrize("problem", [Problem(), Problem(title="  ", detail="")], ids=["no-members", "blank-members"])
def test_a_problem_naming_no_title_or_detail_leaves_the_body_in_the_message(problem: Problem) -> None:
    """End the message with the body when the problem names neither a title nor a detail that is not blank."""
    assert str(UpstreamStatusError("boom", status_code=400, body="raw", problem=problem)) == "boom (status=400) — raw"


def test_a_problems_title_and_detail_are_cut_to_the_snippets_limit() -> None:
    """Cut the problem's title and detail to 300 characters, marked with ``…``, as a body snippet is."""
    error = UpstreamStatusError("boom", status_code=400, problem=Problem(detail="x" * 301))
    assert str(error).rpartition(" — ")[2] == "x" * 300 + "…"


@pytest.mark.parametrize("source", [None, ""])
def test_an_unnamed_source_adds_no_prefix(source: str | None) -> None:
    """Prefix the message only for a named source, so an empty name never renders as ``[]``."""
    err = ClientError("boom", source=source)
    assert str(err) == "boom"
    assert err.source == source


#: Builders rather than instances: the test adds a note, and a shared instance would carry it into the next run.
_ERRORS: list[Callable[[], ClientError]] = [
    lambda: ClientError("boom", source="X"),
    lambda: TransportError("net down", source="Y"),
    lambda: ClientTimeoutError("slow", source="Z"),
    lambda: UpstreamStatusError("order rejected: INVALID_SIZE_PRECISION", status_code=400, source="C"),
    lambda: RateLimitError("429", status_code=429, source="P"),
    lambda: AuthError("bad creds", status_code=403, code="FAILED", source="Q", body="denied"),
    lambda: ResponseParseError("truncated", source="R"),
]


@pytest.mark.parametrize("build", _ERRORS)
def test_client_errors_survive_a_reduce_round_trip(build: Callable[[], ClientError]) -> None:
    """Rebuild every ``ClientError`` exactly through its reduce protocol, as an unpickler does.

    ``copy.deepcopy`` replays ``__reduce_ex__`` (here :meth:`ClientError.__reduce__`) just as ``pickle.loads`` would,
    without deserializing bytes. ``pickle.dumps`` succeeding shows that the rebuild function is importable by name,
    which is the one extra thing unpickling needs.
    """
    err = build()
    err.add_note("context")
    restored = copy.deepcopy(err)
    assert type(restored) is type(err)
    assert str(restored) == str(err)
    assert restored.__dict__ == err.__dict__
    assert restored.__notes__ == ["context"]
    assert b"_rebuild_client_error" in pickle.dumps(err)
