# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""``sanitize_url`` and ``redact_secrets``: what every ``ClientError`` message does to a URL before naming it."""

from __future__ import annotations

import uuid
from typing import Final

import pytest

from headgate._url import is_secret_param, redact_secrets, register_secret_params, sanitize_url


def test_a_url_without_a_query_is_returned_as_is() -> None:
    """Return a URL with no query, fragment or userinfo unchanged."""
    assert sanitize_url("series/observations") == "series/observations"


def test_a_secret_parameter_is_redacted_and_the_others_are_kept() -> None:
    """Replace a secret parameter's value with a literal ``***``, as userinfo and the fragment are, and keep the others.

    A sanitized URL is for display, never for sending, so the placeholder is not percent-encoded: a search for ``***``
    finds every redacted part.
    """
    assert sanitize_url("https://api.x/obs?series_id=GDP&api_key=abc") == "https://api.x/obs?series_id=GDP&api_key=***"


def test_every_part_is_masked_with_the_same_placeholder() -> None:
    """Show the same ``***`` for userinfo, a query value and a fragment credential."""
    assert (
        sanitize_url("https://u:p@x.test/a?api_key=s#access_token=t")
        == "https://***@x.test/a?api_key=***#access_token=***"
    )


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://user:hunter2@api.example.test/x", "https://***@api.example.test/x"),
        ("https://user:p@ss@api.example.test/x", "https://***@api.example.test/x"),
        (
            "https://api.example.test/cb#access_token=abc&state=s",
            "https://api.example.test/cb#access_token=***&state=s",
        ),
        (
            "https://bucket.example.test/f?X-Amz-Signature=abc&x=1",
            "https://bucket.example.test/f?X-Amz-Signature=***&x=1",
        ),
        ("https://api.example.test/token?refresh_token=abc", "https://api.example.test/token?refresh_token=***"),
        ("https://api.example.test/x?api%5Fkey=abc", "https://api.example.test/x?api%5Fkey=***"),
        ("https://ghp_SECRETTOKEN@api.example.test/x", "https://***@api.example.test/x"),
        ("https://user:@api.example.test/x", "https://***@api.example.test/x"),
        ("https://user:pa#ss@api.example.test/x", "https://***@api.example.test/x"),
        ("https://us#er:pw@api.example.test/x?api_key=k", "https://***@api.example.test/x?api_key=***"),
        ("https://api.example.test/x#a@b", "https://api.example.test/x#a@b"),
    ],
)
def test_credentials_outside_known_query_names_are_redacted(url: str, expected: str) -> None:
    """Redact the whole userinfo, a fragment credential, and a percent-encoded parameter name.

    A bare username is redacted too, since a token sent as the username (``https://ghp_…@host``) is how several hosts
    take one. A raw ``#`` in the userinfo ends the host early when the URL is split, so the whole userinfo is still
    found; an ``@`` in a fragment after a path is no userinfo.
    """
    assert sanitize_url(url) == expected


@pytest.mark.parametrize("name", ["assertion", "subject_token", "actor_token", "device_code", "code_verifier"])
def test_an_oauth_grants_own_credential_is_redacted(name: str) -> None:
    """Redact what an OAuth grant sends the token endpoint as its credential, as a token mint's hop may carry it.

    The JWT bearer grant's ``assertion`` (RFC 7523), token exchange's ``subject_token`` and ``actor_token`` (RFC 8693),
    the device grant's ``device_code`` (RFC 8628) and PKCE's ``code_verifier`` (RFC 7636).
    """
    url = f"https://login.example.test/token?{name}=s3cr3t&scope=read"

    assert sanitize_url(url) == f"https://login.example.test/token?{name}=***&scope=read"


@pytest.mark.parametrize(
    "name",
    [
        "otp",
        "OTP",
        "otp_code",
        "otpToken",
        "totp",
        "one_time_password",
        "passcode",
        "mfa_code",
        "verification_code",
    ],
)
def test_a_one_time_code_is_redacted(name: str) -> None:
    """Redact the one-time code a verification endpoint takes, under each name it goes by: it showed as it was sent."""
    assert sanitize_url(f"https://api.example.test/verify?user=1&{name}=123456") == (
        f"https://api.example.test/verify?user=1&{name}=***"
    )


#: One-time codes under the name of the channel or the factor they come by, each as an API spells it.
_ONE_TIME_COMPOUNDS: Final = pytest.mark.parametrize(
    "name",
    [
        "email_otp",
        "sms_otp",
        "totp_code",
        "mfa_token",
        "2fa_code",
        "2FA-Code",
        "TokenCode",
        "oobCode",
        "oob_code",
        "binding_code",
        "recovery_code",
        "backup_code",
        "twofactorcode",
        "two_factor_code",
        "one-time-code",
        "otp_attempt",
        "sms_code",
        "email_code",
    ],
)


@_ONE_TIME_COMPOUNDS
def test_a_one_time_code_named_for_its_channel_or_factor_is_redacted(name: str) -> None:
    """Redact a one-time code under a compound name, the channel or the factor it came by: it showed as it was sent.

    ``email_otp``, ``sms_otp``, ``totp_code``, ``mfa_token`` and ``2fa_code`` were shown in clear, as were AWS STS's MFA
    ``TokenCode``, Firebase's ``oobCode`` and Auth0's ``oob_code``, ``binding_code`` and ``recovery_code``.
    """
    assert sanitize_url(f"https://api.example.test/verify?user=1&{name}=123456") == (
        f"https://api.example.test/verify?user=1&{name}=***"
    )


@_ONE_TIME_COMPOUNDS
def test_a_one_time_code_named_for_its_channel_or_factor_is_redacted_in_free_text(name: str) -> None:
    """Redact the same names in a message and in a fragment, ``2fa_code`` among them, whose name starts with a digit.

    A pair's name starts at its word's first ASCII letter, so ``2fa_code`` was compared as ``fa_code``, no secret.
    """
    assert redact_secrets(f"failed to reach 'https://api.example.test/verify?{name}=123456'") == (
        f"failed to reach 'https://api.example.test/verify?{name}=***'"
    )
    assert sanitize_url(f"https://api.example.test/cb#{name}=123456") == f"https://api.example.test/cb#{name}=***"


@pytest.mark.parametrize("name", ["footprint", "spotprice", "otp_rate", "otpStatus", "security_code", "phone_code"])
def test_a_name_that_only_holds_a_one_time_codes_name_is_kept(name: str) -> None:
    """Keep a name that holds ``otp`` or ``code`` but names no one-time code: names are listed, never matched in part.

    A rule that redacted every name holding ``otp`` would catch ``footprint`` and ``spotprice``, and a security's code
    or a country calling code is no credential.
    """
    url = f"https://api.example.test/quote?{name}=92"

    assert sanitize_url(url) == url
    assert redact_secrets(f"failed to reach '{url}'") == f"failed to reach '{url}'"


#: An API's or an app's secret, and a client's key, each as an API spells it.
_KEYS_AND_SECRETS: Final = pytest.mark.parametrize(
    "name",
    [
        "api_secret",
        "apiSecret",
        "app_secret",
        "APP-SECRET",
        "consumer_secret",
        "consumerSecret",
        "secret_key",
        "SecretKey",
        "access_key_secret",
        "AccessKeySecret",
        "client_key",
        "clientKey",
        "x-api-key",
        "X_API_KEY",
        "oauth_signature",
        "oauth_token",
        "private_token",
        "PRIVATE-TOKEN",
        "api_token",
        "apiToken",
        "auth_key",
        "subscription-key",
        "Subscription-Key",
        "hapikey",
        "application_key",
        "applicationKey",
        "app_key",
        "APP-KEY",
    ],
)


@_KEYS_AND_SECRETS
def test_an_apps_secret_or_a_clients_key_is_redacted(name: str) -> None:
    """Redact an API's, an app's or a consumer's secret, a secret or access key secret, a client key and ``x-api-key``.

    Each was shown in clear in a message, an event and httpx2's ``HTTP Request:`` log line, as it was sent.
    """
    assert sanitize_url(f"https://api.example.test/orders?user=1&{name}=s3cr3t") == (
        f"https://api.example.test/orders?user=1&{name}=***"
    )


@_KEYS_AND_SECRETS
def test_an_apps_secret_or_a_clients_key_is_redacted_in_free_text(name: str) -> None:
    """Redact the same names in a message and in a fragment."""
    assert redact_secrets(f"failed to reach 'https://api.example.test/orders?{name}=s3cr3t'") == (
        f"failed to reach 'https://api.example.test/orders?{name}=***'"
    )
    assert sanitize_url(f"https://api.example.test/cb#{name}=s3cr3t") == f"https://api.example.test/cb#{name}=***"


@pytest.mark.parametrize(
    "name",
    [
        "access_key_id",
        "client_key_id",
        "secret_key_hint",
        "api_secret_rotated_at",
        "x-api-key-name",
        "keys",
        "oauth_signature_method",
        "oauth_token_type",
        "private_token_expires",
        "api_token_name",
        "auth_key_id",
        "subscription-key-name",
        "hapikey_owner",
        "application_key_id",
        "app_key_id",
        "snapp_key",
    ],
)
def test_a_name_that_only_holds_a_secrets_name_is_kept(name: str) -> None:
    """Keep a name that holds a secret's or a key's name but names none: an access key id is not secret, nor a hint."""
    url = f"https://api.example.test/keys?{name}=AKIA0001"

    assert sanitize_url(url) == url
    assert redact_secrets(f"failed to reach '{url}'") == f"failed to reach '{url}'"


def test_a_parameter_named_code_is_kept() -> None:
    """Keep ``code``, though an authorization code rides under it: the name is far too common to redact everywhere.

    A country code, a currency or an error code is no credential, and every URL headgate shows would lose it.
    """
    assert sanitize_url("https://api.example.test/rates?code=GBP") == "https://api.example.test/rates?code=GBP"


@pytest.mark.parametrize(
    "url",
    [
        "https://api.example.test/x?a=1&b=2&a=3",
        "https://api.example.test/x?flag&q=a%20b+c",
        "https://api.example.test/x?raw=%FF",
        "https://api.example.test/x;params?q=1",
    ],
)
def test_a_url_with_no_credential_is_kept_byte_for_byte(url: str) -> None:
    """Keep repeated names in order, a bare flag, the original encoding, and path params.

    The URL a message names is the one that was sent; decoding and re-encoding the query would reorder repeated names,
    turn ``flag`` into ``flag=``, ``%20`` into ``+`` and an invalid ``%FF`` into a replacement character.
    """
    assert sanitize_url(url) == url


def test_only_the_secret_value_changes_among_repeated_names() -> None:
    """Redact the secret in place, leaving the parameters around it where they were."""
    assert sanitize_url("https://x.test/?a=1&key=k&a=3") == "https://x.test/?a=1&key=***&a=3"


def test_redact_secrets_replaces_secret_pairs_in_free_text() -> None:
    """Redact a ``name=value`` pair in a message, stopping the value at a quote or whitespace."""
    text = "bad response from 'https://x.test/?apikey=abc&q=1' and token=def end"
    assert redact_secrets(text) == "bad response from 'https://x.test/?apikey=***&q=1' and token=*** end"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("_token=x", "_token=***"),
        ("1token=x", "1token=***"),
        ("-token=x", "-token=***"),
        ("étoken=x", "étoken=***"),
        ("_-1token=x", "_-1token=***"),
        ("a.token=x", "a.token=***"),
        ("xtoken=x", "xtoken=x"),
        ("a=btoken=x", "a=btoken=x"),
        ("123=x", "123=x"),
        ("é=x", "é=x"),
        ("token= token=x", "token= token=***"),
        ("BearerAuth(token=) takes the token alone", "BearerAuth(token=) takes the token alone"),
        ("Minted(token=)", "Minted(token=)"),
        ("token=)x", "token=***"),
        ("(token=abc)", "(token=***"),
    ],
)
def test_a_pair_name_starts_at_the_first_ascii_letter_of_its_word(text: str, expected: str) -> None:
    """Start a pair's name at the first ASCII letter of its word, and never inside a word.

    A word is a run of letters, digits, ``_`` and ``-``. What precedes the first ASCII letter (``_``, a digit, ``-``,
    a non-ASCII letter) is kept in front of the name; a word that starts with another ASCII letter (``xtoken``) is a
    name of its own, and a value runs to the next ``&``, space or quote, so ``a=btoken=x`` holds one pair. A word with
    no ASCII letter (``123``, ``é``) holds no name, and a pair with an empty value (``token=``), or with only the
    ``)`` that closes the parentheses around it (``BearerAuth(token=)``), is not one: it was shown as
    ``BearerAuth(token=***``. A ``)`` that ends a value is masked with it, since a credential may end in one.
    """
    assert redact_secrets(text) == expected


def test_a_registered_name_is_secret_whatever_its_spelling() -> None:
    """Fold a registered name like a listed one: case-insensitive, with ``_`` and ``-`` ignored."""
    # The registry is process-wide and add-only, so a name unique to this run keeps the test independent of order.
    unique = f"zz{uuid.uuid4().hex}"
    assert not is_secret_param(f"{unique}-registered")
    register_secret_params([f"{unique.upper()}_Registered"])
    assert is_secret_param(f"{unique}-registered")
    redacted = sanitize_url(f"https://x.test/?{unique}registered=v")
    assert redacted == f"https://x.test/?{unique}registered=***"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "failed to reach https://user:pw@h.test/x?token=abc",
            "failed to reach https://***@h.test/x?token=***",
        ),
        ("cloning 'https://ghp_SECRET@github.test/o/r.git'", "cloning 'https://***@github.test/o/r.git'"),
        ("see https://h.test/a@b and //not-a-host", "see https://h.test/a@b and //not-a-host"),
        ("failed to reach https://user:p@ss@h.test/x", "failed to reach https://***@h.test/x"),
        ("failed to reach https://user:p@ss@h.test?q=a@b", "failed to reach https://***@h.test?q=a@b"),
        ("see https://u:p@w@[::1]:8080/x", "see https://***@[::1]:8080/x"),
        ("failed to reach https://user:p@ss@h.test", "failed to reach https://***@h.test"),
        ("failed to reach https://u:p;w@d@h.test/x", "failed to reach https://***@h.test/x"),
        ("failed to reach https://user:p@ss@h.test#f=a@b", "failed to reach https://***@h.test#f=a@b"),
        ("see https://u:pw@h1.test https://x@h2.test/y", "see https://***@h1.test https://***@h2.test/y"),
        ("failed to reach https://user:pa#ss@h.test/x", "failed to reach https://***@h.test/x"),
        ("failed to reach https://us#er:p@ss@h.test/x", "failed to reach https://***@h.test/x"),
    ],
)
def test_redact_secrets_replaces_a_url_userinfo_in_free_text(text: str, expected: str) -> None:
    """Redact the whole userinfo of a URL in a message, a password's bare ``@`` included, and not an ``@`` after it."""
    assert redact_secrets(text) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://u:pw@[::1/x?api_key=SECRET", "http://***@[::1/x?api_key=***"),
        ("http://u:p@ss@[::1/x?api_key=SECRET", "http://***@[::1/x?api_key=***"),
    ],
)
def test_a_url_too_malformed_to_split_is_redacted_as_text_rather_than_raising(url: str, expected: str) -> None:
    """Redact an unclosed IPv6 bracket's URL as free text: its message must still be safe, and it must not raise."""
    assert sanitize_url(url) == expected
