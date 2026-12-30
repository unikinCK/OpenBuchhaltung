"""Sperre je Gesellschaft für Vorgänge, die nacheinander laufen müssen."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from domain.models import Company


def lock_company_for_snapshot(session: Session, company_id: int) -> None:
    """Festhalten läuft je Gesellschaft nacheinander, sonst gäbe es Fassungen doppelt."""
    session.execute(
        select(Company.id).where(Company.id == company_id).with_for_update(key_share=True)
    )
