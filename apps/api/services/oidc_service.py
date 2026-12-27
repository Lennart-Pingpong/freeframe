"""OpenID Connect sign-in: the authorization code flow with PKCE, against the one
provider in the environment.

What belongs to one attempt (state, nonce, PKCE verifier) travels in a signed
ticket the browser holds until the provider sends it back, so nothing is stored
here. `redeem` returns issuer and subject, and an account belongs to a login only
once it is connected to exactly that pair.

With OIDC_SIGNUP_GROUP, `redeem` also lets only members of that group through and
returns what the provider says about them. The email address in there is a claim,
not a proof: at many providers people type it in themselves.
"""
import base64
import hashlib
import logging
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import quote_plus, urlencode

import httpx
import jwt
from fastapi import HTTPException

from ..config import settings
from .auth_service import decode_token

logger = logging.getLogger(__name__)

Purpose = Literal["login", "connect"]

TICKET_TYPE = "oidc_ticket"
TICKET_MINUTES = 10
REQUEST_TIMEOUT_SECONDS = 5.0
CACHE_SECONDS = 300.0
CLOCK_SKEW_SECONDS = 60

# The provider signs with its private key. An HMAC algorithm would accept a token
# signed with something public, such as the published key itself.
SIGNING_ALGORITHMS = (
    "RS256", "RS384", "RS512", "PS256", "PS384", "PS512",
    "ES256", "ES384", "ES512", "EdDSA",
)

UNAVAILABLE_DETAIL = "The sign-in provider is not answering right now. Try again in a moment."
EXPIRED_DETAIL = "This sign-in has expired or was cancelled. Please start again."
REFUSED_DETAIL = (
    "The sign-in provider's answer could not be accepted. Please start again, "
    "and tell an admin if it keeps happening."
)
# Coded, because the web app shows it as a state of things, not as an error.
GROUP_REQUIRED_DETAIL = {
    "code": "oidc_group_required",
    "message": (
        "Your login is not in the group that may use this server. "
        "Ask an admin to add you to it at the sign-in provider, then try again."
    ),
}

# RFC 6749 section 5.2. Only these are logged: the rest of an error answer is
# free text that can repeat the code.
_TOKEN_ERRORS = frozenset({
    "invalid_request", "invalid_client", "invalid_grant", "unauthorized_client",
    "unsupported_grant_type", "invalid_scope",
})

_documents: dict[str, tuple[float, dict]] = {}


def _request(method: str, url: str, **kwargs) -> tuple[int, dict]:
    """Status and JSON object of an answer below 500; anything else is a 503."""
    try:
        response = httpx.request(
            method, url, timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=False, **kwargs
        )
        body = response.json()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError) as exc:
        logger.error("OIDC: no usable answer from %s (%s)", url, type(exc).__name__)
        raise HTTPException(status_code=503, detail=UNAVAILABLE_DETAIL) from None
    if response.status_code >= 500 or not isinstance(body, dict):
        logger.error("OIDC: no usable answer from %s (HTTP %s)", url, response.status_code)
        raise HTTPException(status_code=503, detail=UNAVAILABLE_DETAIL)
    return response.status_code, body


def _document(url: str, *, fresh: bool = False) -> dict:
    cached = _documents.get(url)
    if cached and not fresh and time.monotonic() - cached[0] < CACHE_SECONDS:
        return cached[1]
    status, body = _request("GET", url)
    if status != 200:
        logger.error("OIDC: %s answered HTTP %s", url, status)
        raise HTTPException(status_code=503, detail=UNAVAILABLE_DETAIL)
    _documents[url] = (time.monotonic(), body)
    return body


def _provider() -> dict:
    url = settings.oidc_issuer.rstrip("/") + "/.well-known/openid-configuration"
    document = _document(url)
    needed = ["authorization_endpoint", "token_endpoint", "jwks_uri"]
    if settings.oidc_signup_group:
        needed.append("userinfo_endpoint")
    missing = [key for key in needed if not isinstance(document.get(key), str)]
    if document.get("issuer") != settings.oidc_issuer or missing:
        logger.error(
            "OIDC: %s names the issuer %r and OIDC_ISSUER is %r (they must be identical, "
            "trailing slash included); missing: %s",
            url, document.get("issuer"), settings.oidc_issuer, missing or "nothing",
        )
        raise HTTPException(status_code=503, detail=UNAVAILABLE_DETAIL)
    return document


def _redirect_uri() -> str:
    # From the configuration, never from the Host header, which the caller picks.
    return settings.frontend_url.strip().rstrip("/") + "/login/oidc"


def _scope(provider: dict) -> str:
    if not settings.oidc_signup_group:
        return "openid"
    supported = provider.get("scopes_supported")
    # Not a standard scope, and a provider may refuse one it does not know.
    groups = isinstance(supported, list) and "groups" in supported
    return "openid profile email" + (" groups" if groups else "")


def start(purpose: Purpose, user_id: uuid.UUID | None = None) -> tuple[str, str]:
    """The provider's sign-in URL and the ticket that `redeem` wants back."""
    provider = _provider()
    endpoint = provider["authorization_endpoint"]
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    query = urlencode({
        "response_type": "code",
        "client_id": settings.oidc_client_id,
        "redirect_uri": _redirect_uri(),
        "scope": _scope(provider),
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge.rstrip(b"=").decode(),
        "code_challenge_method": "S256",
        # On a shared browser the provider may still have someone else signed in,
        # and would connect their login without asking.
        **({"prompt": "login"} if purpose == "connect" else {}),
    })
    ticket = jwt.encode(
        {
            "type": TICKET_TYPE,
            "purpose": purpose,
            "user_id": str(user_id) if user_id else None,
            "state": state,
            "nonce": nonce,
            "verifier": verifier,
            "exp": datetime.now(timezone.utc) + timedelta(minutes=TICKET_MINUTES),
        },
        settings.jwt_secret, algorithm=settings.jwt_algorithm,
    )
    return f"{endpoint}{'&' if '?' in endpoint else '?'}{query}", ticket


def redeem(
    ticket: str, state: str, code: str, purpose: Purpose, user_id: uuid.UUID | None = None
) -> tuple[tuple[str, str], dict]:
    """Trade the provider's code for the verified (issuer, subject) behind it, and
    the person's userinfo, which is empty without OIDC_SIGNUP_GROUP."""
    attempt = decode_token(ticket)
    if (
        not attempt
        or attempt.get("type") != TICKET_TYPE
        or attempt["purpose"] != purpose
        or attempt["user_id"] != (str(user_id) if user_id else None)
        or attempt["state"] != state
    ):
        raise HTTPException(status_code=400, detail=EXPIRED_DETAIL)
    provider = _provider()
    tokens = _exchange_code(provider, code, attempt["verifier"])
    try:
        claims = _verified_claims(provider, tokens["id_token"], attempt["nonce"])
    except (jwt.PyJWTError, ValueError, TypeError, AttributeError) as exc:
        logger.warning("OIDC: refused an id_token (%s)", type(exc).__name__)
        raise HTTPException(status_code=400, detail=REFUSED_DETAIL) from None
    profile = {}
    if settings.oidc_signup_group:
        profile = _userinfo(provider, tokens.get("access_token"), claims["sub"])
        _require_group(profile)
    return (claims["iss"], claims["sub"]), profile


def _userinfo(provider: dict, access_token: object, subject: str) -> dict:
    status, body = _request(
        "GET", provider["userinfo_endpoint"], headers={"Authorization": f"Bearer {access_token}"}
    )
    # OpenID Connect Core section 5.3.2: an answer about anyone else must not be used.
    if status != 200 or body.get("sub") != subject:
        logger.warning("OIDC: userinfo answered HTTP %s, or for another subject", status)
        raise HTTPException(status_code=400, detail=REFUSED_DETAIL)
    return body


def _require_group(profile: dict) -> None:
    groups = profile.get("groups")
    # In a string, `in` would also find the group inside another one's name.
    if not isinstance(groups, list):
        logger.warning("OIDC: userinfo has no list of groups, so nobody can be in OIDC_SIGNUP_GROUP")
    elif settings.oidc_signup_group in groups:
        return
    raise HTTPException(status_code=403, detail=GROUP_REQUIRED_DETAIL)


def picture(profile: dict, max_bytes: int) -> tuple[bytes, str] | None:
    """The person's profile picture and its MIME type. May raise httpx errors.

    People may be able to set this address themselves, so this server only follows
    it to the provider's own origin, and nowhere from there."""
    address = profile.get("picture")
    if not isinstance(address, str):
        return None
    url, issuer = httpx.URL(address), httpx.URL(settings.oidc_issuer)
    if (url.scheme, url.host, url.port) != (issuer.scheme, issuer.host, issuer.port):
        logger.warning("OIDC: left out a profile picture that is not on the provider's own address")
        return None
    content = b""
    deadline = time.monotonic() + REQUEST_TIMEOUT_SECONDS
    with httpx.stream(
        "GET", url, timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=False,
        headers={"Accept-Encoding": "identity"},
    ) as response:
        if response.status_code != 200:
            return None
        # Raw, because a compressed answer could unpack to any size.
        for chunk in response.iter_raw():
            content += chunk
            if len(content) > max_bytes or time.monotonic() > deadline:
                return None
    # The header is whatever the uploader made the provider say.
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return content, "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return content, "image/jpeg"
    if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return content, "image/webp"
    return None


def _exchange_code(provider: dict, code: str, verifier: str) -> dict:
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": _redirect_uri(),
        "code_verifier": verifier,
    }
    auth = None
    # client_secret_basic is what a provider supports unless it says otherwise.
    methods = provider.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
    if settings.oidc_client_secret and "client_secret_basic" in methods:
        auth = (quote_plus(settings.oidc_client_id), quote_plus(settings.oidc_client_secret))
    else:
        form["client_id"] = settings.oidc_client_id
        if settings.oidc_client_secret:
            form["client_secret"] = settings.oidc_client_secret
    status, body = _request("POST", provider["token_endpoint"], data=form, auth=auth)
    if status == 200 and isinstance(body.get("id_token"), str):
        return body
    error = body.get("error")
    known = isinstance(error, str) and error in _TOKEN_ERRORS
    logger.warning(
        "OIDC: the token endpoint answered HTTP %s without an id_token (%s)",
        status, error if known else "no standard error code",
    )
    detail = EXPIRED_DETAIL if error == "invalid_grant" else REFUSED_DETAIL
    raise HTTPException(status_code=400, detail=detail)


def _verified_claims(provider: dict, id_token: str, nonce: str) -> dict:
    try:
        claims = _decode(provider, id_token, fresh_keys=False)
    except jwt.InvalidSignatureError:
        # The provider may have changed its keys since they were cached.
        claims = _decode(provider, id_token, fresh_keys=True)
    if claims["nonce"] != nonce:
        raise jwt.InvalidTokenError("nonce")
    authorized_party = claims.get("azp")
    if authorized_party is None and isinstance(claims["aud"], list) and len(claims["aud"]) > 1:
        raise jwt.MissingRequiredClaimError("azp")
    if authorized_party not in (None, settings.oidc_client_id):
        raise jwt.InvalidAudienceError("azp")
    # 255 is the specification's limit, and the column's.
    if not 0 < len(claims["sub"]) <= 255:
        raise jwt.InvalidTokenError("sub")
    return claims


def _decode(provider: dict, id_token: str, *, fresh_keys: bool) -> dict:
    header = jwt.get_unverified_header(id_token)
    algorithm = header.get("alg")
    if algorithm not in SIGNING_ALGORITHMS:
        raise jwt.InvalidAlgorithmError("alg")
    keys = [
        key for key in _document(provider["jwks_uri"], fresh=fresh_keys).get("keys", [])
        if key.get("use", "sig") == "sig"
        and key.get("alg", algorithm) == algorithm
        and ("kid" not in header or key.get("kid") == header["kid"])
    ]
    # Without a kid the key has to be the only candidate.
    if len(keys) != 1:
        raise jwt.InvalidSignatureError("no matching key")
    return jwt.decode(
        id_token,
        jwt.PyJWK(keys[0], algorithm=algorithm),
        algorithms=[algorithm],
        audience=settings.oidc_client_id,
        issuer=settings.oidc_issuer,
        leeway=CLOCK_SKEW_SECONDS,
        options={"require": ["iss", "sub", "aud", "exp", "iat", "nonce"]},
    )
