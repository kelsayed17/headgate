# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""URL handling: path-segment escaping, queries kept as written, and redacting credentials from a URL or a message.

**Escaping.** Interpolating a caller's value straight into an f-string path lets that value control the URL's
structure rather than occupy one segment of it::

    f"/v2/positions/{symbol}"        symbol = "../../v2/account"
      -> httpx2 resolves the dot segments
      -> DELETE https://api.example.test/v2/account

The same gap is an ordinary correctness bug wherever a legitimate identifier contains a slash: an unescaped ``BTC/USD``
builds ``/v2/positions/BTC/USD``, a different endpoint. Escaping belongs in the client because the client is the layer
that builds URLs; every layer above it deals in real, unescaped identifiers (``BTC/USD`` is the symbol), and pushing
escaping up would corrupt the value for display, comparison and the response models. :func:`render_path` renders a
t-string path and escapes every interpolation with :func:`escape_segment`. Query parameters need none of this: httpx2
encodes ``params=`` itself.

**Queries as written.** httpx2 changes a query's parameters by decoding the query and encoding it again, which loses a
percent-escape that is not UTF-8 (``%E9`` becomes ``%EF%BF%BD``) and rewrites a name with no value (``uploads`` becomes
``uploads=``) and a ``;``. :func:`without_query_names` and :func:`with_query_pairs` drop and add parameters on the
query as written instead, for the call's ``params=``, a ``QueryParamAuth``'s key, the credential guard and the HTTP
cache's key alike.

**Redaction.** :data:`SECRET_QUERY_PARAMS` names the query parameters that carry a credential, and every client adds
the names its auth and middleware declare (``credential_params``) with :func:`register_secret_params`, as a
``QueryParamAuth`` adds the names it injects. :func:`sanitize_url` redacts every URL a ``ClientError``
message names, :func:`redact_secrets` redacts ``name=value`` pairs and URL userinfo in free text such as an httpx2
exception message, and the HTTP cache strips the same parameters before it stores a request. A URL's whole userinfo is a
credential, a bare ``user@`` included: a token sent as the username (``https://ghp_…@host``) is how several hosts
take one.
"""

import re
from string.templatelib import Template
from typing import TYPE_CHECKING, Final, LiteralString
from urllib.parse import quote, unquote_plus, urlsplit, urlunsplit

import httpx2

if TYPE_CHECKING:
    from collections.abc import Container, Iterable, Sequence

__all__ = [
    "SECRET_QUERY_PARAMS",
    "CallUrl",
    "escape_segment",
    "hide_userinfo",
    "is_secret_param",
    "query_pairs",
    "redact_secrets",
    "register_secret_params",
    "render_path",
    "route_template",
    "sanitize_url",
    "with_query_pairs",
    "without_query_names",
]

#: What a call takes as its URL: a literal, a t-string (escaped, and the call's route) or an absolute ``httpx2.URL`` (a
#: wire URL, sent as it is; a relative one is refused at the call). A computed ``str`` is none of these: it skipped
#: escaping.
CallUrl = LiteralString | Template | httpx2.URL

#: Query parameter names that carry a credential, compared after :func:`_fold` (case-insensitive, ``_`` and ``-``
#: ignored).
SECRET_QUERY_PARAMS: Final = frozenset(
    {
        # API keys and generic secrets: an API's, an app's or a consumer's secret, a secret key and Alibaba Cloud's
        # access key secret, a client's key, the key an API gateway takes as x-api-key, Azure API Management's
        # subscription-key, HubSpot's hapikey, Datadog's application_key and an app's key, GitLab's private_token, an
        # API's token and an auth key. Each is listed, never matched in part: an access key id (access_key_id) is no
        # secret.
        "apikey",
        "key",
        "accesskey",
        "privatekey",
        "secret",
        "clientsecret",
        "apisecret",
        "appsecret",
        "consumersecret",
        "secretkey",
        "accesskeysecret",
        "clientkey",
        "xapikey",
        "subscriptionkey",
        "hapikey",
        "applicationkey",
        "appkey",
        "authkey",
        "privatetoken",
        "apitoken",
        "auth",
        "password",
        "passwd",
        "pwd",
        # tokens (OAuth 2.0, OpenID Connect, sessions)
        "token",
        "accesstoken",
        "authtoken",
        "refreshtoken",
        "idtoken",
        "clientassertion",
        "jwt",
        "session",
        "sessionid",
        "crumb",
        # one-time codes: a one-time password (otp, totp) under each name a second factor's check takes it, the channel
        # or the factor it came by included, as AWS STS (TokenCode), Firebase (oobCode), Auth0 (oob_code, binding_code,
        # recovery_code, mfa_token), Steam (twofactorcode), Devise (otp_attempt) and HTML (one-time-code) name it. Each
        # name is listed, never matched in part: a name holding "otp" would catch footprint and spotprice.
        "otp",
        "otpcode",
        "otptoken",
        "totp",
        "totpcode",
        "onetimepassword",
        "onetimecode",
        "passcode",
        "mfacode",
        "mfatoken",
        "2facode",
        "twofactorcode",
        "verificationcode",
        "emailotp",
        "emailcode",
        "smsotp",
        "smscode",
        "tokencode",
        "oobcode",
        "bindingcode",
        "recoverycode",
        "backupcode",
        "otpattempt",
        # what an OAuth grant sends the token endpoint as its credential: the JWT bearer grant's assertion, token
        # exchange's subject and actor tokens, the device grant's code and PKCE's verifier. Not "code", the
        # authorization code's name: far too common a name (a country, currency or error code) to redact everywhere.
        "assertion",
        "subjecttoken",
        "actortoken",
        "devicecode",
        "codeverifier",
        # signatures, including AWS SigV4, Google Cloud Storage signed URLs and OAuth 1.0's, which carries the
        # consumer's secret itself under PLAINTEXT; and OAuth 1.0's token, sent beside it
        "sig",
        "signature",
        "oauthsignature",
        "oauthtoken",
        "xamzsignature",
        "xamzcredential",
        "xamzsecuritytoken",
        "xgoogsignature",
        "xgoogcredential",
    }
)

#: Names added by :func:`register_secret_params`, folded. Process-global and add-only: over-redacting is safe.
_registered_secret_params: set[str] = set()

#: The placeholder that replaces a credential.
_REDACTED: Final = "***"

#: A ``name=value`` pair in free text. The value stops at ``&``, whitespace or a quote, which is where an URL embedded
#: in an exception message ends; a value that is only a ``)`` there closes the parentheses the pair is written in
#: (``BearerAuth(token=) takes``), so it is no value, while a ``)`` that ends a longer value is masked with it, since a
#: credential may end in one. The name starts at the first ASCII letter of its word (a run of ``[\w-]``), and what
#: precedes that letter (digits, ``_``, ``-``, non-ASCII letters) is matched in group 1 and kept. A match starts only
#: at the start of a word, so a word with no ``=`` after it costs one full attempt; trying every letter as a start
#: would be quadratic in the word's length. Group 1 is possessive: giving a character back never lets ``[A-Za-z]``
#: match it.
_PAIR: Final = re.compile(r"(?<![\w-])((?:(?![A-Za-z])[\w-])*+)([A-Za-z][\w-]*)=(?!\)(?:[&\s'\"]|$))([^&\s'\"]+)")

#: The userinfo of a URL in free text: everything between ``//`` and the last ``@`` before the first ``/``, ``?`` or
#: ``#``. The last, because a password may hold a bare ``@`` (``//user:p@ss@host``), and stopping at the first would
#: leave the rest of it in the message. When no ``@`` comes before a ``#``, a raw ``#`` in the userinfo
#: (``//user:pa#ss@host``) is taken as part of it, up to the last ``@`` before the first ``/`` or ``?``.
_USERINFO: Final = re.compile(r"//(?:[^/?#\s'\"]+@|[^/?#\s'\"]*#[^/?\s'\"]*@)")

#: A value that escapes to nothing but dots is a structural dot segment, not data. See :func:`escape_segment`.
_DOT_SEGMENTS: Final = {".": "%2E", "..": "%2E%2E"}


def _fold(name: str) -> str:
    """Normalize a parameter name for comparison: lower case, with ``_`` and ``-`` removed."""
    return name.lower().replace("_", "").replace("-", "")


def register_secret_params(names: Iterable[str]) -> None:
    """Treat *names* as credential parameters from now on, in every client in the process."""
    _registered_secret_params.update(_fold(n) for n in names)


def is_secret_param(name: str) -> bool:
    """Return whether the query parameter *name* carries a credential."""
    folded = _fold(name)
    return folded in SECRET_QUERY_PARAMS or folded in _registered_secret_params


def redact_secrets(text: str) -> str:
    """Return *text* with every URL userinfo, and the value of every credential ``name=value`` pair, replaced.

    A userinfo (``//user:pw@`` or ``//token@``) becomes ``//***@``; a pair whose name is a credential keeps its name. A
    name is a credential's from its word's first ASCII letter on (``_token``), or as the whole word (``2fa_code``).
    """
    text = _USERINFO.sub(f"//{_REDACTED}@", text)
    return _PAIR.sub(
        lambda m: f"{m[1]}{m[2]}={_REDACTED}" if is_secret_param(m[2]) or is_secret_param(m[1] + m[2]) else m[0], text
    )


#: Everything up to a URL's last ``@``, after its scheme and slashes when it has both (group 1, kept): the userinfo of a
#: URL nothing parsed, a password with a ``/``, a quote or a space in it included, and one written with no ``//`` or no
#: scheme, whose user name looks like a scheme (``user:pw@host``, ``token:x@host``) and goes with the password.
_ANY_USERINFO: Final = re.compile(r"^((?>(?:[A-Za-z][A-Za-z0-9+.-]*:)?/+))?.*@", re.DOTALL)


def hide_userinfo(url: str) -> str:
    """Return the configured *url* with every secret hidden, its userinfo whatever it holds, for a message or a repr.

    :func:`redact_secrets` finds a userinfo in free text, so it stops at a character a URL in a sentence ends with; a
    URL given as a setting is the whole string, so everything up to its last ``@`` is hidden, a ``@`` in its path
    included, which a message can spare.
    """
    return redact_secrets(_ANY_USERINFO.sub(rf"\g<1>{_REDACTED}@", url, count=1))


def escape_segment(value: object) -> str:
    """Escape *value* as exactly one URL path segment.

    *value* is stringified first, since call sites pass ``UUID`` and ``int`` ids as well as ``str``. ``safe=""`` is the
    point: :func:`urllib.parse.quote` keeps ``/`` by default. Everything structural (``/``, ``?``, ``#``, whitespace)
    is percent-encoded, while characters legal inside a segment survive, notably the ``.`` in ``BRK.B``.

    Keeping ``.`` legal means a value made only of dots would reach the URL as a live dot segment, which httpx2
    resolves: ``DELETE /v2/positions/.`` collapses to ``DELETE /v2/positions``, which closes **every** position
    instead of one. So ``.`` and ``..`` map to their percent-encoded forms, which httpx2 does not resolve. The mapping
    applies only when the whole escaped value is dots, so ``BRK.B`` and a literal ``..`` between two holes (a
    ``{start}..{end}`` range) are untouched.

    :raises ValueError: if *value* is empty. ``t"/v2/positions/{symbol}"`` with ``""`` would render
        ``/v2/positions/``, one trailing slash from the collection endpoint, and a router that strips the slash with a
        301 or 308 re-sends the request there. No path segment is legitimately empty.
    """
    escaped = quote(str(value), safe="")
    if not escaped:
        msg = "empty URL path segment"
        raise ValueError(msg)
    return _DOT_SEGMENTS.get(escaped, escaped)


def render_path(template: Template) -> str:
    """Render a t-string URL path, escaping every interpolation with :func:`escape_segment` by default.

    An f-string is one flat ``str`` by the time anything sees it, but a :class:`~string.templatelib.Template` keeps
    its literals and its holes apart, so ``t"/v2/positions/{symbol}"`` yields ``BTC%2FUSD`` with nothing for the
    author to remember.

    Only two things splice verbatim:

    * A nested ``Template``, trusted for what it is rather than what it says, so shared prefixes stay unannotated:
      ``render_path(t"{_PREFIX}/accounts")`` with ``_PREFIX = t"/api/v3"`` gives ``"/api/v3/accounts"``. A nested
      template's own holes are still escaped, so trust attaches to structure, never to the values inside it. A
      ``:raw`` spec on a ``Template`` is ignored, so it cannot launder those values.
    * A value formatted with the reserved spec ``raw`` (``t"/x/{fragment:raw}"``), the one escape hatch for a pre-built
      fragment. It is a spec rather than a second function so that every unescaped interpolation is written ``:raw}``
      at its point of use. A spec can itself be interpolated (``t"/x/{v:{spec}}"`` with ``spec = "raw"``), which
      renders unescaped without matching a search for ``:raw}``.

    Any other ``format_spec`` is applied first and the result escaped, so ``t"/shvol{d:%Y%m%d}.txt"`` reads as its
    f-string counterpart did. Recursion is bounded: ``Template`` is immutable, so a cycle cannot be built.

    :raises TypeError: if *template* is not a ``Template``. A ``str`` would otherwise iterate as literal characters and
        come back unchanged: an f-string's already-interpolated, unescaped text passing silently through.
    :raises ValueError: if an interpolation carries a conversion (``!r``, ``!s``, ``!a``), which a URL segment almost
        never wants and which dropping silently would change what the equivalent f-string did.
    """
    if not isinstance(template, Template):
        msg = f"render_path() takes a t-string Template, got {type(template).__name__}"
        raise TypeError(msg)

    out: list[str] = []
    for part in template:
        if isinstance(part, str):
            out.append(part)
            continue
        if part.conversion is not None:
            msg = f"conversion !{part.conversion} is not supported in a URL path: {part.expression!r}"
            raise ValueError(msg)
        if isinstance(part.value, Template):
            out.append(render_path(part.value))
        elif part.format_spec == "raw":
            out.append(str(part.value))
        else:
            value = format(part.value, part.format_spec) if part.format_spec else str(part.value)
            out.append(escape_segment(value))
    return "".join(out)


def route_template(template: Template) -> str:
    """Return the route a t-string URL path names: its literal text with each hole written as ``{expression}``.

    ``t"series/{series_id}/observations"`` gives ``"series/{series_id}/observations"`` whatever the id, so events and
    traces can group calls by endpoint without the values in them. A nested ``Template`` contributes its own route; a
    format spec, ``:raw`` included, is not shown.
    """
    out: list[str] = []
    for part in template:
        if isinstance(part, str):
            out.append(part)
        elif isinstance(part.value, Template):
            out.append(route_template(part.value))
        else:
            out.append(f"{{{part.expression}}}")
    return "".join(out)


def _redact_query(query: str, *, every_value: bool) -> str:
    """Return *query* with the value of every credential parameter replaced, and every other byte kept as it was.

    Names are compared decoded, so ``api%5Fkey`` is caught too; *every_value* replaces each pair's value whatever its
    name. The placeholder is written as a literal ``***``, not percent-encoded: a sanitized URL is for display, never
    for sending.
    """
    pairs: list[str] = []
    for pair in query.split("&"):
        name, has_value, _ = pair.partition("=")
        secret = (every_value and bool(has_value)) or is_secret_param(unquote_plus(name))
        pairs.append(f"{name}={_REDACTED}" if secret else pair)
    return "&".join(pairs)


def _redact_userinfo(netloc: str) -> str:
    """Return *netloc* with its whole userinfo, when it has one, replaced by ``***``."""
    userinfo, _, hostport = netloc.rpartition("@")
    return f"{_REDACTED}@{hostport}" if userinfo else netloc


def sanitize_url(url: str, *, every_value: bool = False) -> str:
    """Return *url* with its credentials replaced by ``***``, for display; it never raises.

    Each part is masked with the same literal ``***``, never percent-encoded, so a search for ``***`` finds every one:

    * the whole userinfo: ``https://user:pw@host`` becomes ``https://***@host``;
    * the value of each secret query parameter, its name kept as it was sent: ``?api_key=s`` becomes ``?api_key=***``,
      and ``?api%5Fkey=s`` (a name compared decoded) becomes ``?api%5Fkey=***``;
    * the value of each secret ``name=value`` pair in the fragment (an OAuth implicit-flow ``#access_token=``).

    *every_value* replaces the value of every query parameter, for a URL whose parameters no declaration names (a
    request an auth sends of its own), so no name tells which holds a credential.

    A sanitized URL is for showing, not for sending. Everything else in the URL is kept byte for byte, so the URL a
    message names is the one that was sent. A URL too malformed to split (an unclosed IPv6 bracket), or one whose
    userinfo holds a raw ``#``, is redacted as free text with :func:`redact_secrets` instead, since its message still
    has to be safe to show.
    """
    if not any(marker in url for marker in ("?", "#", "@")):
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return redact_secrets(url)
    if "@" in parts.fragment and "@" not in parts.netloc and not parts.path and not parts.query:
        # A raw '#' in the userinfo (user:pa#ss@host) ends the host early, so the rest of it is in the fragment.
        return redact_secrets(url)
    return urlunsplit(
        parts._replace(
            netloc=_redact_userinfo(parts.netloc),
            query=_redact_query(parts.query, every_value=every_value),
            fragment=redact_secrets(parts.fragment),
        )
    )


def query_pairs(url: httpx2.URL) -> list[tuple[str, str]]:
    """Return the ``&``-separated pairs of *url*'s query, each as written beside its name as httpx2 decodes one.

    The name is decoded (percent-escapes, ``+`` as a space, a byte that is not UTF-8 replaced) to be compared, and only
    for that; the pair is kept as written. A URL without a query has no pairs.
    """
    query = url.query.decode()
    return [(unquote_plus(part.partition("=")[0]), part) for part in query.split("&")] if query else []


def without_query_names(url: httpx2.URL, names: Container[str]) -> httpx2.URL:
    """Return *url* without the pairs of its query whose decoded name is in *names*, every other byte as written.

    *url* itself is returned when no pair is dropped, and a URL with no query at all when every pair is.
    """
    pairs = query_pairs(url)
    kept = [part for name, part in pairs if name not in names]
    return url if len(kept) == len(pairs) else url.copy_with(query="&".join(kept).encode() or None)


def with_query_pairs(url: httpx2.URL, pairs: Sequence[tuple[str, str | int | float | bool | None]]) -> httpx2.URL:
    """Return *url* with *pairs* after its query as written, encoded as httpx2 encodes ``params=``; *url* for none."""
    if not pairs:
        return url
    query, added = url.query.decode(), str(httpx2.QueryParams(list(pairs)))
    return url.copy_with(query=(f"{query}&{added}" if query else added).encode())
