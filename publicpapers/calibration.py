"""Private hidden-test bank.

Live items and answer keys are not stored in this repository. Boot loads the
bank from the database. A tiny fake fixture bank lives under tests/ for
automated tests and local development. The public items that used to ship
in this module are burned and should be retired after a private bank is
seeded.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from publicpapers.models import CalibrationBankItem

logger = logging.getLogger("publicpapers")

# SHA-256 of the four public item texts that used to live in this module.
# The texts themselves are omitted so this file is not an answer key.
BURNED_PUBLIC_ITEM_HASHES = frozenset(
    {
        "2cb779c43bb621fa8c1ed84fb07d6f4ed078a557b87b0ea42722ee9cfcc303e9",
        "d0fce6c6a73c605da07a5ffa90122fad2e2cd0e4bafdcb10da0bbbdb06921d1a",
        "992f835cdfd2267602566830bc9de9cfce4adf56b78cb9237d9fc015cca1a996",
        "09a1dcab43cb5010be69691151e943cd0fbbf87fe1a6809cc149546de2e509c1",
    }
)


def item_text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def is_burned_public_item(text: str) -> bool:
    return item_text_hash(text) in BURNED_PUBLIC_ITEM_HASHES


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _parse_when(value) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return _as_utc(value)
    text = str(value).strip().replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    return _as_utc(parsed)


def bank_item_is_active(row: CalibrationBankItem, now: datetime) -> bool:
    if not row.active or row.retired_at is not None:
        return False
    start = _as_utc(row.active_from)
    end = _as_utc(row.active_until)
    moment = _as_utc(now) or now
    if start is not None and moment < start:
        return False
    if end is not None and moment >= end:
        return False
    return True


def spec_from_row(row: CalibrationBankItem) -> dict:
    return {
        "bank_id": row.id,
        "slug": row.slug,
        "kind": row.kind,
        "text": row.text,
        "answer_key": row.answer_key,
        "template_id": row.template_id,
        "rotation_id": row.rotation_id,
    }


def active_bank_specs(session: Session, now: datetime) -> list[dict]:
    rows = list(session.scalars(select(CalibrationBankItem)))
    return [spec_from_row(row) for row in rows if bank_item_is_active(row, now)]


def parse_bank_payload(payload: dict | list) -> tuple[str, list[dict]]:
    if isinstance(payload, list):
        rotation_id = ""
        items = payload
    elif isinstance(payload, dict):
        rotation_id = str(payload.get("rotation_id") or "")
        items = payload.get("items") or []
    else:
        raise ValueError("calibration bank must be a JSON object or list")
    if not isinstance(items, list):
        raise ValueError("calibration bank items must be a list")
    specs: list[dict] = []
    for index, raw in enumerate(items):
        if not isinstance(raw, dict):
            raise ValueError(f"calibration item {index} is not an object")
        text = str(raw.get("text") or "").strip()
        kind = str(raw.get("kind") or "statistic").strip() or "statistic"
        answer = raw.get("answer_key")
        if not text or not isinstance(answer, dict):
            raise ValueError(f"calibration item {index} needs text and answer_key")
        slug = str(raw.get("slug") or f"item-{index + 1}").strip()
        specs.append(
            {
                "slug": slug,
                "kind": kind,
                "text": text,
                "answer_key": answer,
                "template_id": (str(raw["template_id"]) if raw.get("template_id") else None),
                "rotation_id": str(raw.get("rotation_id") or rotation_id),
                "active": bool(raw.get("active", True)),
                "active_from": _parse_when(raw.get("active_from")),
                "active_until": _parse_when(raw.get("active_until")),
            }
        )
    return rotation_id, specs


def load_bank_file(path: str | Path) -> tuple[str, list[dict]]:
    raw = Path(path).read_text(encoding="utf-8")
    return parse_bank_payload(json.loads(raw))


def load_bank_bytes(blob: bytes) -> tuple[str, list[dict]]:
    return parse_bank_payload(json.loads(blob.decode("utf-8")))


def import_bank_specs(session: Session, specs: list[dict], *, now: datetime, new_id) -> dict:
    """Upsert bank rows by slug. Does not print texts or answer keys."""
    existing = {
        row.slug: row
        for row in session.scalars(select(CalibrationBankItem))
    }
    inserted = 0
    updated = 0
    inserted_ids: list[str] = []
    updated_ids: list[str] = []
    for spec in specs:
        row = existing.get(spec["slug"])
        if row is None:
            row_id = new_id()
            session.add(
                CalibrationBankItem(
                    id=row_id,
                    slug=spec["slug"],
                    kind=spec["kind"],
                    text=spec["text"],
                    answer_key=spec["answer_key"],
                    template_id=spec.get("template_id"),
                    rotation_id=spec.get("rotation_id") or "",
                    active=bool(spec.get("active", True)),
                    active_from=spec.get("active_from"),
                    active_until=spec.get("active_until"),
                    retired_at=None,
                    created_at=now,
                )
            )
            inserted += 1
            inserted_ids.append(row_id)
            continue
        row.kind = spec["kind"]
        row.text = spec["text"]
        row.answer_key = spec["answer_key"]
        row.template_id = spec.get("template_id")
        row.rotation_id = spec.get("rotation_id") or row.rotation_id
        row.active = bool(spec.get("active", True))
        row.active_from = spec.get("active_from")
        row.active_until = spec.get("active_until")
        if row.active:
            row.retired_at = None
        updated += 1
        updated_ids.append(row.id)
    session.flush()
    return {
        "inserted": inserted,
        "updated": updated,
        "total": inserted + updated,
        "inserted_ids": inserted_ids,
        "updated_ids": updated_ids,
    }


def deactivate_active_bank(session: Session, now: datetime) -> list[str]:
    """Mark the current active set inactive. Rows stay in history."""
    deactivated: list[str] = []
    for row in session.scalars(select(CalibrationBankItem)):
        if row.active or row.retired_at is None:
            if row.active and row.retired_at is None:
                row.active = False
                row.retired_at = now
                deactivated.append(row.id)
            elif row.active:
                row.active = False
                deactivated.append(row.id)
    session.flush()
    return deactivated


def insert_bank_specs(session: Session, specs: list[dict], *, now: datetime, new_id) -> dict:
    """Insert a new rotation. Existing slugs stay in history and are not overwritten."""
    existing = set(session.scalars(select(CalibrationBankItem.slug)))
    inserted_ids: list[str] = []
    for spec in specs:
        slug = spec["slug"]
        if slug in existing:
            raise ValueError(f"calibration slug already exists: {slug}")
        row_id = new_id()
        session.add(
            CalibrationBankItem(
                id=row_id,
                slug=slug,
                kind=spec["kind"],
                text=spec["text"],
                answer_key=spec["answer_key"],
                template_id=spec.get("template_id"),
                rotation_id=spec.get("rotation_id") or "",
                active=bool(spec.get("active", True)),
                active_from=spec.get("active_from"),
                active_until=spec.get("active_until"),
                retired_at=None,
                created_at=now,
            )
        )
        existing.add(slug)
        inserted_ids.append(row_id)
    session.flush()
    return {"inserted": len(inserted_ids), "inserted_ids": inserted_ids}


def rotate_bank_specs(session: Session, specs: list[dict], *, now: datetime, new_id) -> dict:
    """Deactivate the live set and insert the new set. Does not change scores."""
    deactivated_ids = deactivate_active_bank(session, now)
    inserted = insert_bank_specs(session, specs, now=now, new_id=new_id)
    return {
        "deactivated": len(deactivated_ids),
        "deactivated_ids": deactivated_ids,
        "inserted": inserted["inserted"],
        "inserted_ids": inserted["inserted_ids"],
    }


def retire_bank_slug(session: Session, slug: str, now: datetime) -> bool:
    row = session.scalar(select(CalibrationBankItem).where(CalibrationBankItem.slug == slug))
    if row is None:
        return False
    row.active = False
    row.retired_at = now
    session.flush()
    return True


def calibration_specs() -> list[dict]:
    """Compatibility helper for tests that still import this name.

    Production code loads the private bank. This function returns no live
    items so a public checkout cannot recover an answer key.
    """
    return []
