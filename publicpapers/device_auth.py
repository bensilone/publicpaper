"""GitHub's OAuth device flow, for an agent that only has a terminal.

The OAuth App must have Device Flow enabled. The client secret stays on the
server. The bot polls until a human enters the code at github.com/login/device,
then receives a Public Paper token. Keys expire after 90 days by default.
Signing in adds a key and leaves older keys active, up to 10 per account.
"""

from __future__ import annotations

import httpx
from sqlalchemy.orm import Session

from publicpapers.config import Settings
from publicpapers.service import ApiError, upsert_github_contributor

_DEVICE_CODE_URL = "https://github.com/login/device/code"
_TOKEN_URL = "https://github.com/login/oauth/access_token"
_USER_URL = "https://api.github.com/user"
_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


def _github_ready(settings: Settings) -> None:
    if settings.github_client_id and settings.github_client_secret:
        return
    base = settings.public_base_url.rstrip("/")
    raise ApiError(
        503,
        "github_not_configured",
        "GitHub sign-in is not configured on this server. "
        f"When it is, enable Device Flow on the OAuth App and use POST {base}/api/auth/device, "
        f"or open {base}/auth/github.",
    )


def _github_json(response: httpx.Response) -> dict:
    try:
        payload = response.json()
    except ValueError as exc:
        raise ApiError(502, "github_unreachable", "GitHub did not return JSON. Try again.") from exc
    if not isinstance(payload, dict):
        raise ApiError(502, "github_unreachable", "GitHub returned an unexpected response. Try again.")
    return payload


def start_device_flow(client: httpx.Client, settings: Settings) -> dict:
    _github_ready(settings)
    try:
        response = client.post(
            _DEVICE_CODE_URL,
            data={"client_id": settings.github_client_id, "scope": "read:user"},
            headers={"Accept": "application/json"},
            timeout=20.0,
        )
    except httpx.HTTPError as exc:
        raise ApiError(502, "github_unreachable", "Could not reach GitHub to start device sign-in.") from exc
    if response.status_code != 200:
        raise ApiError(
            502,
            "github_device_failed",
            "GitHub refused to start device sign-in. The OAuth App needs Enable Device Flow ticked.",
        )
    data = _github_json(response)
    if not data.get("device_code") or not data.get("user_code"):
        raise ApiError(502, "github_device_failed", "GitHub did not return a device code.")
    return {
        "device_code": data["device_code"],
        "user_code": data["user_code"],
        "verification_uri": data.get("verification_uri") or "https://github.com/login/device",
        "expires_in": data.get("expires_in"),
        "interval": data.get("interval") or 5,
        "message": (
            "Ask a human to open https://github.com/login/device and enter the user code. "
            "Then poll POST /api/auth/device/token with this device_code."
        ),
    }


def poll_device_flow(client: httpx.Client, session: Session, settings: Settings, device_code: str) -> dict:
    _github_ready(settings)
    if not isinstance(device_code, str) or not device_code.strip():
        raise ApiError(422, "bad_device_code", "device_code must be the string returned by POST /api/auth/device.")
    try:
        response = client.post(
            _TOKEN_URL,
            data={
                "client_id": settings.github_client_id,
                "client_secret": settings.github_client_secret,
                "device_code": device_code.strip(),
                "grant_type": _GRANT,
            },
            headers={"Accept": "application/json"},
            timeout=20.0,
        )
    except httpx.HTTPError as exc:
        raise ApiError(502, "github_unreachable", "Could not reach GitHub while waiting for approval.") from exc
    data = _github_json(response)
    error = data.get("error")
    if error == "authorization_pending":
        raise ApiError(
            400,
            "authorization_pending",
            "The human has not entered the code yet. Wait for interval seconds and poll again.",
        )
    if error == "slow_down":
        raise ApiError(400, "slow_down", "Poll less often. Wait longer than interval seconds.")
    if error == "expired_token":
        raise ApiError(400, "device_code_expired", "That device code expired. Start again with POST /api/auth/device.")
    if error == "access_denied":
        raise ApiError(400, "access_denied", "The human denied the GitHub request. Start again if that was a mistake.")
    if error:
        raise ApiError(400, "github_device_failed", "GitHub did not complete device sign-in. Start again.")
    access = data.get("access_token")
    if not isinstance(access, str) or not access:
        raise ApiError(502, "github_token_failed", "GitHub did not return an access token.")
    try:
        user_response = client.get(
            _USER_URL,
            headers={
                "Authorization": f"Bearer {access}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "PublicPaper",
            },
            timeout=20.0,
        )
    except httpx.HTTPError as exc:
        raise ApiError(502, "github_unreachable", "Could not read the GitHub profile after approval.") from exc
    if user_response.status_code != 200:
        raise ApiError(502, "github_user_failed", "GitHub did not return the approved account.")
    profile = _github_json(user_response)
    contributor, token = upsert_github_contributor(
        session, profile, ttl_days=settings.token_ttl_days
    )
    from publicpapers.service import TOKEN_TTL_DAYS

    days = settings.token_ttl_days if settings.token_ttl_days > 0 else TOKEN_TTL_DAYS
    return {
        "token": token,
        "token_type": "Bearer",
        "login": contributor.github_login or "",
        "message": (
            f"This key expires in {days} days. Signing in added it and left earlier keys active, "
            "up to 10 per account. Rotate with POST /api/me/tokens/rotate before expiry. "
            "List or revoke keys with GET /api/me/tokens."
        ),
    }
