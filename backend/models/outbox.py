from modules import (
    JSONB,
    TIMESTAMP,
    BigInteger,
    Index,
    Integer,
    Mapped,
    Optional,
    String,
    datetime,
    mapped_column,
    text,
)
from utils import datetime_utc

from .base import Base


class OutboxEvent(Base):
    """
    Transactional outbox. A request writes its domain change and the jobs it
    implies in one database transaction, so a job can't be lost when Redis is
    down or the process dies between commit and enqueue. A relay publishes
    rows to the Redis queue and stamps `published_at`.
    """

    __tablename__ = "outbox_events"
    __table_args__ = (
        Index(
            "ix_outbox_unpublished",
            "id",
            postgresql_where=text("published_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    job_name: Mapped[str] = mapped_column(String(80), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), default=datetime_utc, nullable=False
    )
    published_at: Mapped[Optional[datetime]] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    publish_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )


class CounterFlushBatch(Base):
    """
    Ledger of counter delta batches already applied to SQL. Inserted in the
    same transaction as the counter UPDATEs, so replaying a batch after a crash
    is a no-op instead of a double count.
    """

    __tablename__ = "counter_flush_batches"

    batch_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    applied_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), default=datetime_utc, nullable=False
    )
