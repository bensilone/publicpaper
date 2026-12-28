"""X OAuth 2.0 authorization-code flow with PKCE.

X does not offer a device flow. A person signs in through the browser, then
pastes the Public Paper API key into the agent. Confidential web apps send
HTTP Basic authentication with the client id and secret. PKCE S256 is always
used. The only user lookup is GET /2/users/me?user.fields=created_at.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from urllib.parse import urlencode

import httpx

from publicpapers.config import Settings
from publicpapers.identity import x_ready
from publicpapers.service import ApiError

AUTHORIZE_URL = "https://x.com/i/oauth2/authorize"
TOKEN_URL = "https://api.x.com/2/oauth2/token"
USER_URL = "https://api.x.com/2/users/me"
SCOPES = "tweet.read users.read"


def require_x_ready(settings: Settings) -> None:
    if x_ready(settings):
        return
    raise ApiError(
        503,
        "x_not_configured",
        "X sign-in is not configured on this server.",
    )


def new_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def authorization_url(
    settings: Settings,
    *,
    redirect_uri: str,
    state: str,
    code_challenge: str,
) -> str:
    query = urlencode(
        {
            "response_type": "code",
            "client_id": settings.x_client_id,
            "redirect_uri": redirect_uri,
            "scope": SCOPES,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    )
    return AUTHORIZE_URL + "?" + query


def _basic_header(settings: Settings) -> str:
    raw = f"{settings.x_client_id}:{settings.x_client_secret}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def exchange_code(
    client: httpx.Client,
    settings: Settings,
    *,
    code: str,
    redirect_uri: str,
    code_verifier: str,
) -> str:
    require_x_ready(settings)
    try:
        response = client.post(
            TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": code_verifier,
                "client_id": settings.x_client_id,
            },
            headers={
                "Authorization": _basic_header(settings),
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            timeout=20.0,
        )
    except httpx.HTTPError as exc:
        raise ApiError(502, "x_unreachable", "Could not reach X to finish sign-in.") from exc
    try:
        payload = response.json()
    except ValueError as exc:
        raise ApiError(502, "x_token_failed", "X did not return JSON for the access token.") from exc
    if not isinstance(payload, dict):
        raise ApiError(502, "x_token_failed", "X returned an unexpected token response.")
    access = payload.get("access_token")
    if not isinstance(access, str) or not access:
        raise ApiError(502, "x_token_failed", "X did not return an access token.")
    return access


def fetch_x_profile(client: httpx.Client, access_token: str) -> dict:
    try:
        response = client.get(
            USER_URL,
            params={"user.fields": "created_at"},
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json",
            },
            timeout=20.0,
        )
    except httpx.HTTPError as exc:
        raise ApiError(502, "x_unreachable", "Could not read the X profile.") from exc
    if response.status_code != 200:
        raise ApiError(502, "x_user_failed", "X did not return the signed-in account.")
    try:
        payload = response.json()
    except ValueError as exc:
        raise ApiError(502, "x_user_failed", "X did not return JSON for the account.") from exc
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise ApiError(502, "x_user_failed", "X did not return the signed-in account.")
    user_id = data.get("id")
    username = data.get("username")
    created = data.get("created_at")
    if not user_id or not username or not created:
        raise ApiError(
            502,
            "x_user_failed",
            "X did not return the account id, username, and creation date.",
        )
    return {"id": str(user_id), "username": str(username), "created_at": str(created)}
