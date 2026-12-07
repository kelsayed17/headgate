# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Endpoint deprecation and sunset announcements: the ``Deprecation`` (RFC 9745) and ``Sunset`` (RFC 8594) headers.

A provider retiring an endpoint says so on every response from it. :func:`deprecation_of` reads what a response
announces into a :class:`~headgate.events.DeprecationNoticed` event, and :func:`announce_deprecation` emits it to the
call's observers, once per call, from the final response's head.

Both formats of ``Deprecation`` are read: RFC 9745's structured-field date (``@1688169599``, seconds since the epoch)
and the older drafts' ``true`` or HTTP-date. A date the client's wall clock has not reached is when the endpoint will
be deprecated, as RFC 9745 reads it, so it is announced as not deprecated yet. ``Sunset`` is an HTTP-date. A header
whose value is neither, or names a date ``datetime`` cannot hold in UTC, is ignored, as RFC 9745 asks of an invalid
one. The ``Link`` targets with
``rel="deprecation"`` and ``rel="sunset"`` are reported when either header is, resolved against the request URL and
with any credential in them redacted; a target that is no URL is skipped.
"""

import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Final

import httpx2

from headgate._core import DeprecationNoticed
from headgate._url import sanitize_url
from headgate.pagination._link import parse_link_header

if TYPE_CHECKING:
    from headgate._core import CallContext, CallInfo

__all__ = ["announce_deprecation", "deprecation_of", "parse_deprecation", "parse_http_date"]

#: An RFC 9651 Date: ``@`` and an Integer of at most 15 digits.
_SF_DATE: Final = re.compile(r"@(-?[0-9]{1,15})")

#: What reading a date can raise: a value ``parsedate_to_datetime`` rejects, or a date past ``datetime``'s range, as a
#: timestamp or once converted to UTC.
_DATE_ERRORS = (TypeError, ValueError, OverflowError, OSError)


def parse_http_date(value: str) -> datetime | None:
    """Return the HTTP-date *value* as an aware UTC ``datetime``, or ``None`` when it is not one.

    A date ``datetime`` cannot hold in UTC (the last day of year 9999, in a zone west of UTC) is ``None`` too, as a
    malformed one is: the header is advisory, so it never fails the call.
    """
    try:
        when = parsedate_to_datetime(value.strip())
        return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)
    except _DATE_ERRORS:
        return None


def parse_deprecation(value: str) -> tuple[bool, datetime | None]:
    """Return whether a ``Deprecation`` header *value* is valid, and the date it names.

    ``@<seconds>`` (RFC 9745) and an HTTP-date name a date; ``true`` (the older drafts) names none. Anything else is
    invalid: ``(False, None)``.
    """
    text = value.strip()
    if (match := _SF_DATE.fullmatch(text)) is not None:
        try:
            return True, datetime.fromtimestamp(int(match[1]), UTC)
        except _DATE_ERRORS:
            return False, None
    if text.lower() == "true":
        return True, None
    when = parse_http_date(text)
    return when is not None, when


def _link(response: httpx2.Response, rel: str) -> str | None:
    """Return the target of *response*'s first ``Link`` with relation *rel*, resolved and sanitized, or ``None``.

    The ``Link`` fields are read as RFC 8288 writes them, by the parser :class:`~headgate.pagination.LinkHeader`
    follows: a link's ``rel`` holds relation types separated by spaces, compared without regard to case. A target the
    request URL cannot resolve (``<http://[::1>``) is skipped: the header is advisory, so it never fails the call.
    """
    for value in response.headers.get_list("link"):
        for link in parse_link_header(value):
            if rel in link.rels:
                try:
                    target = response.request.url.join(link.target)
                except httpx2.InvalidURL:
                    continue
                return sanitize_url(str(target))
    return None


def deprecation_of(response: httpx2.Response, call: CallInfo, *, now: float) -> DeprecationNoticed | None:
    """Return the :class:`~headgate.events.DeprecationNoticed` event *response* announces for *call*, or ``None``.

    ``None`` unless the response carries a valid ``Deprecation`` or ``Sunset`` header. The endpoint is deprecated once
    *now*, Unix seconds on the client's wall clock, reaches the date ``Deprecation`` names: RFC 9745 reads a date to
    come as when it will be.
    """
    deprecation = response.headers.get("Deprecation")
    sunset = response.headers.get("Sunset")
    if deprecation is None and sunset is None:
        return None
    valid, deprecated_at = (False, None) if deprecation is None else parse_deprecation(deprecation)
    sunset_at = None if sunset is None else parse_http_date(sunset)
    if not valid and sunset_at is None:
        return None
    return DeprecationNoticed(
        call=call,
        deprecated=valid and (deprecated_at is None or deprecated_at.timestamp() <= now),
        deprecated_at=deprecated_at,
        sunset_at=sunset_at,
        link=_link(response, "deprecation"),
        sunset_link=_link(response, "sunset"),
    )


def announce_deprecation(context: CallContext, response: httpx2.Response, *, now: float) -> None:
    """Emit the :class:`~headgate.events.DeprecationNoticed` event *response* announces, when the call has observers.

    *now* is the client's wall clock, in Unix seconds, which a ``Deprecation`` date is read against.
    """
    if context.observed and (event := deprecation_of(response, context.info, now=now)) is not None:
        context.emit(event)
