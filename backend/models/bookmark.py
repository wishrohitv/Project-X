from modules import (
    TIMESTAMP,
    ForeignKey,
    Index,
    List,
    Mapped,
    Optional,
    String,
    UniqueConstraint,
    datetime,
    mapped_column,
    relationship,
)
from utils import datetime_utc

from .base import Base


class Bookmark(Base):
    __tablename__ = "bookmark"
    __table_args__ = (
        UniqueConstraint("user_id", "post_id", name="uq_bookmark_user_post"),
        Index("ix_bookmark_post_id", "post_id"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id"))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[str] = mapped_column(
        "timestamp", TIMESTAMP(timezone=True), nullable=False, default=datetime_utc
    )
