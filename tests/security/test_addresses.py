# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""Which addresses the SSRF guard refuses, and how :class:`AddressGuard` resolves and vets a host."""

from __future__ import annotations

import ipaddress
import socket
from typing import TYPE_CHECKING, cast

import pytest

from headgate.errors import ForbiddenDestinationError
from headgate.security import forbidden_reason
from headgate.security._addresses import AddressGuard, resolve_with_loop

if TYPE_CHECKING:
    from collections.abc import Sequence

    from headgate.security import AddressCheck, Resolver


@pytest.mark.parametrize(
    ("address", "reason"),
    [
        (str(ipaddress.IPv4Address(0)), "unspecified"),
        ("::", "unspecified"),
        ("127.0.0.1", "loopback"),
        ("127.255.0.9", "loopback"),
        ("::1", "loopback"),
        ("169.254.169.254", "link-local"),
        ("fe80::1%en0", "link-local"),
        ("224.0.0.1", "multicast"),
        ("224.0.1.1", "multicast"),
        ("ff0e::1", "multicast"),
        ("10.0.0.1", "private"),
        ("172.16.0.1", "private"),
        ("192.168.1.1", "private"),
        ("fd00::1", "private"),
        ("fec0::1", "site-local"),
        ("fec0:0:0:ffff::1", "site-local"),
        ("feff:ffff::1", "site-local"),
        ("240.0.0.1", "private"),
        ("2001:db8::1", "private"),
        ("2002:7f00:1::", "private"),
        ("::7f00:1", "reserved"),
        ("100.64.0.1", "non-global"),
        ("::ffff:127.0.0.1", "loopback"),
        ("::ffff:10.0.0.1", "private"),
        ("64:ff9b::7f00:1", "loopback"),
        ("64:ff9b::a9fe:a9fe", "link-local"),
    ],
)
def test_a_non_global_address_is_refused_with_its_reason(address: str, reason: str) -> None:
    """Name why an address that is not globally routable is refused, judging embedded IPv4 by what it reaches."""
    assert forbidden_reason(address) == reason


@pytest.mark.parametrize("address", ["8.8.8.8", "2606:4700::1111", "::ffff:8.8.8.8", "64:ff9b::808:808"])
def test_a_global_address_is_allowed(address: str) -> None:
    """Allow a public address, an IPv4-mapped or NAT64 form of one included."""
    assert forbidden_reason(address) is None


def test_a_name_is_not_an_address() -> None:
    """Raise ``ValueError`` for text that is not an IP address."""
    with pytest.raises(ValueError, match="does not appear to be an IPv4 or IPv6 address"):
        forbidden_reason("example.com")


async def test_the_default_resolver_asks_the_event_loop() -> None:
    """Resolve through the running loop's ``getaddrinfo``, each address once."""
    addresses = await resolve_with_loop("localhost", 80)

    assert addresses
    assert len(addresses) == len(set(addresses))
    assert all(forbidden_reason(address) == "loopback" for address in addresses)


#: A public address the default resolver returns as it is, without asking any name server.
_NUMERIC_HOST = "93.184.216.34"


async def test_the_default_resolver_resolves_the_host_it_is_given() -> None:
    """Resolve the host asked for, not the local machine: a numeric host comes back as itself, once."""
    assert await resolve_with_loop(_NUMERIC_HOST, 443) == [_NUMERIC_HOST]


class _Answer:
    """A resolver answering every name with *addresses*, recording each lookup."""

    def __init__(self, *addresses: str) -> None:
        """Answer with *addresses*."""
        self._addresses = addresses
        self.lookups: list[tuple[str, int]] = []

    async def __call__(self, host: str, port: int) -> Sequence[str]:
        """Record the lookup and answer it."""
        self.lookups.append((host, port))
        return self._addresses


class TestAddressGuard:
    """``AddressGuard``: its lookup answers a host's addresses, and every one must pass its judgment."""

    async def test_a_public_name_returns_its_addresses_in_order(self) -> None:
        """Return the resolver's addresses, in its order, when all are allowed."""
        resolver = _Answer("8.8.8.8", "2606:4700::1111")
        guard = AddressGuard(resolver)

        assert guard.judge("api.example", await guard.lookup("api.example", 443)) == ("8.8.8.8", "2606:4700::1111")
        assert resolver.lookups == [("api.example", 443)]

    @pytest.mark.parametrize("literal", ["127.0.0.1", "::1"])
    async def test_an_ip_literal_is_checked_without_a_lookup(self, literal: str) -> None:
        """Judge an IP literal as it is, never asking the resolver."""
        resolver = _Answer("8.8.8.8")
        guard = AddressGuard(resolver)

        assert await guard.lookup(literal, 80) == (literal,)
        with pytest.raises(ForbiddenDestinationError, match=f"refused to connect to {literal}: it is a loopback"):
            guard.judge(literal, (literal,))
        assert resolver.lookups == []

    def test_one_forbidden_address_refuses_the_name(self) -> None:
        """Refuse a name with any forbidden address among its answers, naming it and the reason."""
        guard = AddressGuard(_Answer())

        with pytest.raises(ForbiddenDestinationError, match=r"resolves to 169\.254\.169\.254, which is a link-local"):
            guard.judge("metadata.example", ("8.8.8.8", "169.254.169.254"))

    async def test_an_empty_answer_is_a_lookup_failure(self) -> None:
        """Raise ``OSError`` for a name that resolves to nothing, as a failed lookup does."""
        with pytest.raises(OSError, match="resolved to no address"):
            await AddressGuard(_Answer()).lookup("void.example", 80)

    def test_the_check_is_injectable(self) -> None:
        """Judge addresses with the check given, so a test can admit a loopback server."""
        guard = AddressGuard(_Answer(), check=lambda _address: None)

        assert guard.judge("api.example", ("127.0.0.1",)) == ("127.0.0.1",)

    @pytest.mark.parametrize(
        ("answer", "got"),
        [
            ([(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))], "tuple among them"),
            (["api.example"], "'api.example', which is no IP address"),
            (None, "NoneType"),
            ("8.8.8.8", "str"),
        ],
        ids=["getaddrinfo-entries", "name", "nothing", "bare-text"],
    )
    async def test_an_answer_that_is_not_addresses_as_text_is_refused_naming_the_resolver(
        self, answer: object, got: str
    ) -> None:
        """Refuse at the lookup an answer that is not IP addresses as text, naming ``resolver=`` and its contract.

        ``getaddrinfo``'s own entries failed in the check as a ``ValueError`` naming no option, and a name would have
        been connected to as it was, unvetted, under a check of your own that admitted it.
        """

        async def resolve(host: str, port: int) -> object:
            del host, port
            return answer

        message = (
            r"^SecurityOptions\(resolver=\.\.\.\) must return the host's IP addresses as text, such as "
            rf"\['93\.184\.216\.34'\] \(got {got}\)$"
        )
        with pytest.raises(TypeError, match=message):
            await AddressGuard(cast("Resolver", resolve)).lookup("api.example", 443)

    def test_a_check_returning_neither_a_reason_nor_none_is_refused_naming_it(self) -> None:
        """Refuse a check's answer that is neither a reason nor ``None``, naming ``check=`` and its contract."""
        guard = AddressGuard(_Answer(), check=cast("AddressCheck", lambda _address: 0))

        with pytest.raises(TypeError, match=r"^SecurityOptions\(check=\.\.\.\) must return .* \(got int\)$"):
            guard.judge("api.example", ("8.8.8.8",))

    def test_guards_with_the_same_resolver_and_check_are_equal(self) -> None:
        """Compare and hash guards by their resolver and check, so two built from one configuration are one guard."""
        resolver = _Answer("8.8.8.8")

        assert AddressGuard(resolver) == AddressGuard(resolver)
        assert len({AddressGuard(resolver), AddressGuard(resolver)}) == 1
        assert AddressGuard(resolver) != AddressGuard(resolver, check=lambda _address: None)
        assert AddressGuard(resolver) != AddressGuard(_Answer("8.8.8.8"))
        assert AddressGuard(resolver) != resolver
