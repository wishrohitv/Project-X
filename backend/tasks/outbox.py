"""
Transactional outbox.

    with the request's session:
        ...domain writes...
        staged = [outbox.stage(session, "notifications.like", {...})]
        session.commit()
    outbox.publish(staged)      # fast path, best effort

If publish fails (Redis down, process killed), the rows stay unpublished and
`relay()` (periodic job "outbox.relay") enqueues them later. Each row is
enqueued with idempotency key "outbox:<id>", so the fast path and the relay
racing each other still produce one job.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import delete, select, update

Log = logging.getLogger(__name__)

RELAY_MIN_AGE_SECONDS = 5  # leave fresh rows to the fast path
PUBLISHED_RETENTION_DAYS = 7


@dataclass(frozen=True)
class StagedEvent:
    id: int
    job_name: str
    payload: dict


def stage(session, job_name: str, payload: dict) -> StagedEvent:
    """Add an outbox row to the caller's transaction."""
    from models import OutboxEvent

    event = OutboxEvent(job_name=job_name, payload=payload)
    session.add(event)
    session.flush()  # assigns the id inside the caller's transaction
    return StagedEvent(id=event.id, job_name=job_name, payload=payload)


def _enqueue(event: StagedEvent) -> None:
    from tasks import enqueue

    enqueue(event.job_name, event.payload, idempotency_key=f"outbox:{event.id}")
    if event.job_name == "counters.delta":
        from services import counter_service

        counter_service.mark_recent_from_payload(event.payload)


def publish(events: list[StagedEvent]) -> int:
    """Enqueue committed outbox rows now. Never raises; returns rows published."""
    events = [e for e in events if e is not None]
    if not events:
        return 0
    from database import SessionLocal
    from models import OutboxEvent
    from utils import datetime_utc

    published: list[int] = []
    for event in events:
        try:
            _enqueue(event)
            published.append(event.id)
        except Exception as e:
            Log.warning(f"Outbox fast-path publish failed, relay will retry: {e!r}")
            break
    if not published:
        return 0
    session = SessionLocal()
    try:
        session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.id.in_(published), OutboxEvent.published_at.is_(None))
            .values(
                published_at=datetime_utc(),
                publish_attempts=OutboxEvent.publish_attempts + 1,
            )
        )
        session.commit()
    except Exception as e:
        # Rows get republished by the relay; the idempotency key drops the duplicate
        session.rollback()
        Log.warning(f"Could not mark outbox rows published: {e!r}")
    finally:
        session.close()
    return len(published)


def relay(limit: int = 200, min_age_seconds: int = RELAY_MIN_AGE_SECONDS) -> int:
    """Publish unpublished rows older than `min_age_seconds`. Returns count."""
    from database import SessionLocal
    from models import OutboxEvent
    from utils import datetime_utc

    session = SessionLocal()
    published = 0
    try:
        rows = session.scalars(
            select(OutboxEvent)
            .where(
                OutboxEvent.published_at.is_(None),
                OutboxEvent.created_at
                <= datetime_utc() - timedelta(seconds=min_age_seconds),
            )
            .order_by(OutboxEvent.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        ).all()
        for row in rows:
            row.publish_attempts += 1
            try:
                _enqueue(StagedEvent(row.id, row.job_name, row.payload))
            except Exception as e:
                Log.warning(f"Outbox relay could not publish row {row.id}: {e!r}")
                break
            row.published_at = datetime_utc()
            published += 1
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    if published:
        Log.info(f"Outbox relay published {published} event(s)")
    return published


def cleanup(retention_days: int = PUBLISHED_RETENTION_DAYS) -> int:
    from database import SessionLocal
    from models import OutboxEvent
    from utils import datetime_utc

    session = SessionLocal()
    try:
        result = session.execute(
            delete(OutboxEvent).where(
                OutboxEvent.published_at.is_not(None),
                OutboxEvent.published_at
                < datetime_utc() - timedelta(days=retention_days),
            )
        )
        session.commit()
        return result.rowcount or 0
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
