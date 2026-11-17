"""Connecting a host's Swiggy account: OAuth 2.1 authorization code with PKCE (S256).

We are the OAuth client here (apps/oauth/services.py is the opposite: we are the server
for AI assistants). The host taps "Connect Swiggy", we send them to Swiggy with a
one-time `state` and a PKCE challenge, Swiggy sends them back to our callback with a
code, and we trade the code (and our verifier) for tokens. The tokens are stored
encrypted and used only on the server, to call Swiggy's Food MCP as that host.

Swiggy's endpoints and our client id come from Swiggy when Builders Club access is
granted; they are settings (SWIGGY_OAUTH_*), so nothing here changes then.
"""

import base64
import hashlib
import logging
import secrets
from datetime import timedelta
from urllib.parse import urlencode

import httpx
from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import APIException

from apps.accounts.models import User
from apps.core.errors import Conflict
from apps.oauth.models import SwiggyAuthRequest, SwiggyConnection

logger = logging.getLogger(__name__)

REQUEST_MINUTES = 10
# Renew a little before the token really ends, so a call never starts with a dead one.
EXPIRY_MARGIN = timedelta(seconds=60)


class NotSetUp(APIException):
    status_code = 503
    default_code = "not_set_up"
    default_detail = "Connecting Swiggy isn't available right now."


class SwiggyDeclined(Conflict):
    """Swiggy said no, or the code could not be traded. The message says what to do."""


def configured() -> bool:
    return bool(
        settings.SWIGGY_OAUTH_AUTHORIZE_URL
        and settings.SWIGGY_OAUTH_TOKEN_URL
        and settings.SWIGGY_OAUTH_CLIENT_ID
        and settings.SWIGGY_TOKEN_KEY
    )


def _need_setup() -> None:
    if not configured():
        raise NotSetUp(
            "Connecting Swiggy isn't switched on yet. "
            "It will be once Swiggy has approved Tiffmate."
        )


def _fernet() -> Fernet:
    try:
        return Fernet(settings.SWIGGY_TOKEN_KEY.encode())
    except (ValueError, TypeError) as error:
        raise NotSetUp("The key that protects Swiggy sign-ins isn't valid.") from error


def seal(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def unseal(value: str) -> str:
    try:
        return _fernet().decrypt(value.encode()).decode()
    except InvalidToken as error:
        raise SwiggyDeclined(
            "Your Swiggy connection can't be read any more. Connect Swiggy again."
        ) from error


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def redirect_uri() -> str:
    return (
        settings.SWIGGY_OAUTH_REDIRECT_URI
        or f"{settings.APP_URL.rstrip('/')}/api/swiggy/callback"
    )


def begin(user: User) -> str:
    """Start connecting: returns the Swiggy address to send the host to."""
    _need_setup()
    now = timezone.now()
    SwiggyAuthRequest.objects.filter(expires_at__lt=now).delete()  # abandoned ones
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)  # 86 characters, within RFC 7636's 43 to 128
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    SwiggyAuthRequest.objects.create(
        user=user,
        state_hash=_hash(state),
        code_verifier=seal(verifier),
        expires_at=now + timedelta(minutes=REQUEST_MINUTES),
    )
    query = {
        "response_type": "code",
        "client_id": settings.SWIGGY_OAUTH_CLIENT_ID,
        "redirect_uri": redirect_uri(),
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    if settings.SWIGGY_OAUTH_SCOPE:
        query["scope"] = settings.SWIGGY_OAUTH_SCOPE
    return f"{settings.SWIGGY_OAUTH_AUTHORIZE_URL}?{urlencode(query)}"


def _token_request(form: dict) -> dict:
    """POST to Swiggy's token endpoint; the body, or SwiggyDeclined."""
    form = {"client_id": settings.SWIGGY_OAUTH_CLIENT_ID, **form}
    if settings.SWIGGY_OAUTH_CLIENT_SECRET:
        form["client_secret"] = settings.SWIGGY_OAUTH_CLIENT_SECRET
    try:
        response = httpx.post(
            settings.SWIGGY_OAUTH_TOKEN_URL,
            data=form,
            headers={"Accept": "application/json"},
            timeout=settings.SWIGGY_TIMEOUT_SECONDS,
        )
        body = response.json()
    except (httpx.HTTPError, ValueError) as error:
        logger.warning("Swiggy token endpoint unreachable or unreadable")
        raise SwiggyDeclined(
            "We couldn't reach Swiggy just now. Try connecting again in a minute."
        ) from error
    if response.status_code != 200 or not body.get("access_token"):
        # Log what Swiggy called the problem, never the request (it holds secrets).
        logger.warning("Swiggy refused a token request: %s", body.get("error"))
        raise SwiggyDeclined("Swiggy didn't accept the sign-in. Connect Swiggy again.")
    return body


def _save(user: User, body: dict, keep_refresh: str = "") -> SwiggyConnection:
    expires_in = body.get("expires_in")
    expires_at = (
        timezone.now() + timedelta(seconds=int(expires_in))
        if isinstance(expires_in, int | float | str) and str(expires_in).isdigit()
        else None
    )
    refresh = body.get("refresh_token") or keep_refresh
    connection, _ = SwiggyConnection.objects.update_or_create(
        user=user,
        defaults={
            "access_token": seal(body["access_token"]),
            "refresh_token": seal(refresh) if refresh else "",
            "expires_at": expires_at,
            "scope": str(body.get("scope", ""))[:200],
        },
    )
    return connection


def finish(state: str, code: str) -> SwiggyConnection:
    """Swiggy sent the host back with a code: trade it for tokens and keep them.

    The state proves this is the host who started it (we made it, it is one-time and
    short-lived). Raises SwiggyDeclined for anything wrong; the caller sends the host
    back to the app with a plain message.
    """
    _need_setup()
    if not state or not code:
        raise SwiggyDeclined("Swiggy didn't send back what we need. Connect again.")
    with transaction.atomic():
        pending = (
            SwiggyAuthRequest.objects.select_for_update()
            .select_related("user")
            .filter(state_hash=_hash(state))
            .first()
        )
        if pending is None:
            raise SwiggyDeclined(
                "This Swiggy sign-in isn't valid any more. Connect Swiggy again."
            )
        user, verifier, expires_at = (
            pending.user,
            unseal(pending.code_verifier),
            pending.expires_at,
        )
        pending.delete()  # one use only, even when what follows fails
    if expires_at <= timezone.now():
        raise SwiggyDeclined("That took too long. Connect Swiggy again.")
    body = _token_request(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri(),
            "code_verifier": verifier,
        }
    )
    return _save(user, body)


def access_token(user: User) -> str:
    """A working Swiggy access token for the host, renewed first if it has run out.
    For the server's own calls to Swiggy; the token is never given to anyone else."""
    _need_setup()
    connection = SwiggyConnection.objects.filter(user=user).first()
    if connection is None:
        raise SwiggyDeclined("Connect your Swiggy account first.")
    stale = (
        connection.expires_at is not None
        and connection.expires_at - EXPIRY_MARGIN <= timezone.now()
    )
    if not stale:
        return unseal(connection.access_token)
    if not connection.refresh_token:
        connection.delete()
        raise SwiggyDeclined("Your Swiggy connection ended. Connect Swiggy again.")
    old_refresh = unseal(connection.refresh_token)
    try:
        body = _token_request(
            {"grant_type": "refresh_token", "refresh_token": old_refresh}
        )
    except SwiggyDeclined:
        connection.delete()  # a refresh token Swiggy refuses will never work again
        raise
    return unseal(_save(user, body, keep_refresh=old_refresh).access_token)


def disconnect(user: User) -> None:
    """Forget the host's Swiggy tokens. If Swiggy has a revocation endpoint, tell it too
    (best effort: the tokens are gone from here either way)."""
    connection = SwiggyConnection.objects.filter(user=user).first()
    if connection is None:
        return
    if settings.SWIGGY_OAUTH_REVOKE_URL:
        try:
            httpx.post(
                settings.SWIGGY_OAUTH_REVOKE_URL,
                data={
                    "client_id": settings.SWIGGY_OAUTH_CLIENT_ID,
                    "token": unseal(
                        connection.refresh_token or connection.access_token
                    ),
                },
                timeout=5,
            )
        except (httpx.HTTPError, SwiggyDeclined):
            logger.warning("could not tell Swiggy to revoke a connection")
    connection.delete()
