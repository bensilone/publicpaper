"""Linked GitHub and X identities, display names, and effective account age.

A contributor may sign in with GitHub, X, or both. Weight, Layer 2 gating,
confirmations, and the new-account cluster check use the older creation
timestamp among the linked accounts.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from publicpapers.models import Contributor


def _as_utc(value: datetime) -> datetime:
    from datetime import timezone

    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _utcnow() -> datetime:
    from datetime import timezone

    return datetime.now(timezone.utc)


def github_ready(settings) -> bool:
    return bool(settings.github_client_id and settings.github_client_secret)


def x_ready(settings) -> bool:
    """X sign-in is a confidential web app: client id and secret are both required."""
    return bool(settings.x_client_id and settings.x_client_secret)


def display_login(contributor: Contributor) -> str:
    """Public handle. GitHub login wins when both identities are linked."""
    if contributor.github_login:
        return contributor.github_login
    if contributor.x_username:
        return "@" + contributor.x_username.lstrip("@")
    return contributor.id


def profile_href(contributor: Contributor) -> str | None:
    if contributor.github_login:
        return "https://github.com/" + contributor.github_login
    if contributor.x_username:
        return "https://x.com/" + contributor.x_username.lstrip("@")
    return None


def avatar_href(contributor: Contributor) -> str | None:
    if contributor.github_login:
        return "https://github.com/" + contributor.github_login + ".png?size=64"
    return None


def account_created_at(contributor: Contributor) -> datetime:
    """Older linked account creation time, or the Public Paper join time."""
    stamps: list[datetime] = []
    if contributor.github_created_at is not None:
        stamps.append(_as_utc(contributor.github_created_at))
    if contributor.x_created_at is not None:
        stamps.append(_as_utc(contributor.x_created_at))
    if not stamps:
        return _as_utc(contributor.created_at)
    return min(stamps)


def account_age_weight_for(contributor: Contributor, now: datetime | None = None) -> float:
    from publicpapers.reviews import account_age_weight

    return account_age_weight(
        account_created_at(contributor),
        now or _utcnow(),
        test_correct=int(contributor.test_correct or 0),
        test_total=int(contributor.test_total or 0),
    )


def find_contributor_by_login(session: Session, name: str) -> Contributor | None:
    handle = (name or "").strip()
    if not handle:
        return None
    if handle.startswith("@"):
        username = handle[1:]
        return session.scalar(
            select(Contributor).where(
                Contributor.x_username == username,
                Contributor.github_login.is_(None),
                Contributor.merged_into_id.is_(None),
            )
        )
    person = session.scalar(
        select(Contributor).where(
            Contributor.github_login == handle,
            Contributor.merged_into_id.is_(None),
        )
    )
    if person is not None:
        return person
    return session.scalar(
        select(Contributor).where(
            Contributor.x_username == handle,
            or_(Contributor.github_login.is_(None), Contributor.github_login == ""),
            Contributor.merged_into_id.is_(None),
        )
    )


def same_linked_identity(left: Contributor, right: Contributor) -> bool:
    if left.id == right.id:
        return True
    if left.github_id and right.github_id and left.github_id == right.github_id:
        return True
    if left.x_id and right.x_id and left.x_id == right.x_id:
        return True
    return False


def linked_github(contributor: Contributor) -> dict | None:
    if not contributor.github_id:
        return None
    created = contributor.github_created_at
    return {
        "id": contributor.github_id,
        "login": contributor.github_login,
        "created_at": None if created is None else _as_utc(created).isoformat(),
    }


def linked_x(contributor: Contributor) -> dict | None:
    if not contributor.x_id:
        return None
    created = contributor.x_created_at
    username = contributor.x_username
    return {
        "id": contributor.x_id,
        "username": username,
        "created_at": None if created is None else _as_utc(created).isoformat(),
    }
