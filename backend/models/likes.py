from modules import (
    TIMESTAMP,
    Enum,
    ForeignKey,
    Index,
    Mapped,
    UniqueConstraint,
    datetime,
    mapped_column,
    text,
)
from utils import datetime_utc

from .base import Base
from .enums import ReactionType


class Likes(Base):
    """
    A user's reaction on a post. The table keeps its historical name "likes";
    `reaction` tells a like from a dislike. A user holds at most one reaction
    per post, enforced by the (user_id, post_id) unique constraint.
    """

    __tablename__ = "likes"
    __table_args__ = (
        UniqueConstraint("user_id", "post_id", name="uq_likes_user_post"),
        Index("ix_likes_post_reaction", "post_id", "reaction"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id"))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    reaction: Mapped[ReactionType] = mapped_column(
        Enum(ReactionType, name="reaction_type"),
        nullable=False,
        default=ReactionType.like,
        server_default=text("'like'"),
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), default=datetime_utc
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        default=datetime_utc,
        onupdate=datetime_utc,
        nullable=True,
    )

    def __repr__(self) -> str:
        return (
            f"Likes(post_id={self.post_id!r}, user_id={self.user_id!r}, "
            f"reaction={self.reaction!r}, created_at={self.created_at!r})"
        )
