# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Which network addresses a guarded client may connect to, and the resolver that finds them.

An address is allowed only when it is globally routable (:attr:`ipaddress.IPv4Address.is_global`) and neither multicast
nor reserved, nor IPv6 site-local (``fec0::/10``), which :mod:`ipaddress` counts as global since RFC 3879 deprecated it,
though networks that still use it route it internally. An address that carries an IPv4 address inside an IPv6 one is
judged by the IPv4 address it reaches: IPv4-mapped (``::ffff:127.0.0.1``) and the NAT64 well-known prefix
(``64:ff9b::7f00:1``), so neither smuggles a loopback or private target past the check, and an IPv6-only network with
DNS64 still reaches public IPv4 hosts. Other transition forms (6to4, Teredo, IPv4-compatible) are not globally routable
or are reserved, so they are refused outright.
"""

import asyncio
import ipaddress
import socket
import types
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Final, cast, override

from headgate._core import named
from headgate.errors import ForbiddenDestinationError

__all__ = ["AddressCheck", "AddressGuard", "Resolver", "deciders", "forbidden_reason", "resolve_with_loop"]


def deciders(part: object) -> tuple[object, ...]:
    """Return what decides *part*, a check or a resolver: a Python method's object and function, else *part* itself.

    Each read of ``tenant.resolve`` builds a new method, equal to the last: its object and its function are what stay.
    """
    # Its exact type, not isinstance: a proxy that forwards __class__ is no method of what it wraps.
    if type(part) is types.MethodType:
        return (part.__self__, part.__func__)
    return (part,)


#: Resolves a host name and port to the IP addresses (as text) a connection may be made to, in preference order. It is
#: an ``async def``, or an object whose ``__call__`` is one: the type takes any function that returns an awaitable, but
#: ``SecurityOptions(resolver=)`` refuses a plain ``def`` returning a coroutine with ``TypeError``. A name it cannot
#: resolve raises ``OSError`` (``socket.gaierror``), which fails the call as a network failure; anything else it raises
#: (a DNS library's own error) fails the call as it is.
type Resolver = Callable[[str, int], Awaitable[Sequence[str]]]

#: Returns why an address (as text) may not be connected to, or ``None`` when it may. It is a plain ``def``: the guard
#: calls it without awaiting.
type AddressCheck = Callable[[str], str | None]

type _Address = ipaddress.IPv4Address | ipaddress.IPv6Address

#: The NAT64 well-known prefix (RFC 6052): the low 32 bits are the IPv4 destination the translator reaches.
_NAT64: Final = ipaddress.IPv6Network("64:ff9b::/96")

#: The low 32 bits of an IPv6 address, where NAT64 carries the IPv4 address.
_LOW_32_BITS: Final = 0xFFFF_FFFF


async def resolve_with_loop(host: str, port: int) -> list[str]:
    """Resolve *host* through the running event loop's ``getaddrinfo``, keeping the order and dropping repeats."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def _reached(address: _Address) -> _Address:
    """Return the address a connection to *address* actually reaches: the IPv4 one it embeds, or itself."""
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return address.ipv4_mapped
        if address in _NAT64:
            return ipaddress.IPv4Address(int(address) & _LOW_32_BITS)
    return address


def forbidden_reason(address: str) -> str | None:
    """Return why the guard refuses *address* (``"loopback"``, ``"site-local"``, ...), or ``None`` when it is allowed.

    *address* is an IPv4 or IPv6 address in text form; an IPv6 zone (``fe80::1%en0``) is accepted.

    :raises ValueError: when *address* is not an IP address.
    """
    ip = _reached(ipaddress.ip_address(address))
    checks = (
        (ip.is_unspecified, "unspecified"),
        (ip.is_loopback, "loopback"),
        (ip.is_link_local, "link-local"),
        # Deprecated (RFC 3879) but still routed inside some networks, and is_global is True for it.
        (isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local, "site-local"),
        (ip.is_multicast, "multicast"),
        (ip.is_private, "private"),
        (ip.is_reserved, "reserved"),
        (not ip.is_global, "non-global"),
    )
    return next((reason for refused, reason in checks if refused), None)


#: How the refusal of a resolver's answer that is not addresses starts: the option, and its contract.
_ANSWER_WANTED: Final = (
    "SecurityOptions(resolver=...) must return the host's IP addresses as text, such as ['93.184.216.34']"
)

#: How the refusal of a check's answer that is neither a reason nor ``None`` starts: the option, and its contract.
_REASON_WANTED: Final = "SecurityOptions(check=...) must return why it refuses an address, a str, or None to admit it"


def _ip_literal(host: str) -> str | None:
    """Return *host* when it is an IP address rather than a name, else ``None``."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return None
    return host


class AddressGuard:
    """Resolve a host and refuse it unless every address it resolves to passes the check.

    Every address must pass, not just the first: a name that answers with one public and one private address could
    otherwise be connected to the private one by any client that falls back along the list. An IP literal is checked
    as it is, without a lookup.

    The two are apart, :meth:`lookup` then :meth:`judge`, so a caller maps the lookup's failures alone onto its own: an
    ``OSError`` the check raises is its own, never a name that did not resolve.
    """

    __slots__ = ("_check", "_resolver")

    def __init__(self, resolver: Resolver = resolve_with_loop, *, check: AddressCheck = forbidden_reason) -> None:
        """Resolve names with *resolver* and judge addresses with *check* (tests widen it to reach loopback servers)."""
        self._resolver = resolver
        self._check = check

    def _identity(self) -> tuple[tuple[int, ...], tuple[int, ...]]:
        """Return what tells this guard from another: the identities of the objects that resolve and judge for it."""
        return (tuple(map(id, deciders(self._resolver))), tuple(map(id, deciders(self._check))))

    @override
    def __eq__(self, other: object) -> bool:
        """Return whether *other* is a guard resolving and judging with the same objects (see :func:`deciders`).

        Never by an equality they define, which may leave out what decides: two checks that compare equal and admit
        different hosts are two guards.
        """
        if not isinstance(other, AddressGuard):
            return NotImplemented
        return self._identity() == other._identity()

    @override
    def __hash__(self) -> int:
        """Hash by the identities :meth:`__eq__` compares."""
        return hash(self._identity())

    async def lookup(self, host: str, port: int) -> tuple[str, ...]:
        """Return the addresses *host* resolves to on *port*, in the resolver's order: an IP literal is its own.

        :raises OSError: when the name does not resolve (``socket.gaierror``), or resolves to nothing.
        :raises TypeError: for an answer that is not IP addresses as text (``getaddrinfo``'s entries, a name),
            naming ``SecurityOptions(resolver=...)``: the check would judge no address, and a connect would look the
            name up itself.
        """
        if _ip_literal(host) is not None:
            return (host,)
        found: object = await self._resolver(host, port)
        if isinstance(found, str | bytes) or not isinstance(found, Iterable):
            msg = f"{_ANSWER_WANTED} (got {named(found)})"
            raise TypeError(msg)
        addresses = tuple(cast("Iterable[object]", found))
        for address in addresses:
            if not isinstance(address, str):
                msg = f"{_ANSWER_WANTED} (got {named(address)} among them)"
                raise TypeError(msg)
            if _ip_literal(address) is None:
                msg = f"{_ANSWER_WANTED} (got {address!r}, which is no IP address)"
                raise TypeError(msg)
        if not addresses:
            msg = f"{host} resolved to no address"
            raise OSError(msg)
        return cast("tuple[str, ...]", addresses)

    def judge(self, host: str, addresses: tuple[str, ...]) -> tuple[str, ...]:
        """Return *addresses*, what :meth:`lookup` found for *host*, when the check admits every one.

        What the check raises is raised as it is.

        :raises ForbiddenDestinationError: when any address is refused.
        :raises TypeError: for a check returning neither a reason (a ``str`` that is not blank) nor ``None`` (a
            ``bool``, whose ``False`` would refuse as surely as ``True``, or a coroutine, which is closed unrun),
            naming ``SecurityOptions(check=...)``.
        """
        for address in addresses:
            reason: object = self._check(address)
            if reason is None:
                continue
            if not isinstance(reason, str):
                if isinstance(reason, types.CoroutineType):
                    reason.close()  # unrun, so Python warns of no coroutine never awaited
                msg = f"{_REASON_WANTED} (got {named(reason)})"
                raise TypeError(msg)
            if not reason.strip():
                msg = f"{_REASON_WANTED} (got {reason!r}, which is blank)"
                raise TypeError(msg)
            where = "is" if _ip_literal(host) is not None else f"resolves to {address}, which is"
            msg = f"refused to connect to {host}: it {where} a {reason} address"
            raise ForbiddenDestinationError(msg)
        return addresses
