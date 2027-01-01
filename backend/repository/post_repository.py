from database import SessionLocal
from models import (
    AccountStatus,
    AgeRating,
    Bookmark,
    Follower,
    Likes,
    Posts,
    Profile,
    ReactionType,
    ReportedPosts,
    Reposts,
    Users,
)
from modules import (
    USE_CLOUDINARY_STORAGE,
    delete,
    json,
    literal,
    logging,
    or_,
    request,
    select,
    time,
    update,
    url_for,
)
from services import counter_service
from settings import Settings
from sqlalchemy.dialects.postgresql import insert as pg_insert
from tasks import outbox
from utils import (
    AppError,
    BadRequestError,
    ForbiddenError,
    InternalServerError,
    ResourceNotFoundError,
    SuccessResponse,
    UnAuthorizedError,
    cache,
    datetime_utc,
    fname,
)

from .feed_repository import _invalidate_post_caches, _query_posts

Log = logging.getLogger(__name__)

POST_CACHE_TTL = 300
LIST_CACHE_TTL = 100
POST_USERS_CACHE_TTL = 800


def _commit_and_publish(session, staged: list) -> None:
    """Commit the domain change and its outbox rows, then publish them."""
    session.commit()
    outbox.publish([s for s in staged if s is not None])


def _parent_counter_deltas(post_like, sign: int) -> list[tuple[str, int, str, int]]:
    """
    Counter deltas a post contributes while it is live: the author's
    post_count (non-replies) and the parent's reply_count / quote_count
    (public only). Must match counter_repository.TRUE_*_COUNTS.
    """
    deltas = []
    if not post_like.is_reply:
        deltas.append(("user", post_like.user_id, "post_count", sign))
    if post_like.parent_post_id and post_like.visibility:
        field = "reply_count" if post_like.is_reply else "quote_count"
        deltas.append(("post", post_like.parent_post_id, field, sign))
    return deltas


def _get_reactable_post(session, post_id: int, session_user_id: int):
    """A post the user may interact with: exists, not deleted, public or own."""
    post = session.execute(
        select(Posts.id, Posts.user_id, Posts.visibility).where(
            Posts.id == post_id, Posts.is_deleted.is_(False)
        )
    ).first()
    if not post or (not post.visibility and post.user_id != session_user_id):
        raise ResourceNotFoundError("Post not found")
    return post


def _create_post(
    user_id: int,
    text: str | None,
    tags: str | None,
    media_url: str | None,
    media_public_id: str | None,
    file_type: str | None,
    file_extension: str | None,
    age_rating: str,
    category: int,
    parent_post_id: int | None = None,
    is_reply: bool = False,
    visibility: bool = True,
    replying_to: list[str] | None = None,
):
    session = SessionLocal()
    try:
        if parent_post_id is not None:
            parent = session.execute(
                select(Posts.id).where(
                    Posts.id == parent_post_id, Posts.is_deleted.is_(False)
                )
            ).first()
            if not parent:
                raise ResourceNotFoundError("Parent post not found")

        new_post = Posts(
            user_id=user_id,
            text=text,
            tags=tags,
            media_url=media_url,
            media_public_id=media_public_id,
            file_type=file_type,
            file_extension=file_extension,
            visibility=visibility,
            age_rating=age_rating,
            category=category,
            is_reply=is_reply,
            parent_post_id=parent_post_id,
            replying_to=replying_to,
        )
        session.add(new_post)
        session.flush()

        staged = [
            counter_service.stage_deltas(session, _parent_counter_deltas(new_post, +1)),
            # Reply and mention notifications for the thread and @mentions
            outbox.stage(
                session,
                "notifications.reply_n_mention",
                {
                    "parent_post_id": parent_post_id,
                    "post_id": new_post.id,
                    "mentioned_usernames_by_system": replying_to,
                    "session_user_id": user_id,
                    "text": text or "",
                },
            ),
        ]
        if text:
            # Bot answers when @nara is tagged
            staged.append(
                outbox.stage(
                    session,
                    "bot.process_user_requests",
                    {
                        "text": text,
                        "current_post_id": new_post.id,
                        "replying_to": replying_to,
                        "parent_post_id": parent_post_id,
                    },
                )
            )
        new_post_id = new_post.id
        _commit_and_publish(session, staged)
        _invalidate_post_caches(parent_post_id, viewer_ids=(user_id,))
        return SuccessResponse(
            message="post upload successfully",
            status_code=200,
            data={"post_id": new_post_id},
        )
    except AppError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError("Error while uploading post to database") from e
    finally:
        session.close()


def _reaction_deltas(
    post_id: int, previous: ReactionType | None, current: ReactionType | None
) -> list[tuple[str, int, str, int]]:
    if previous == current:
        return []
    deltas = []
    if previous is not None:
        deltas.append(("post", post_id, f"{previous.value}_count", -1))
    if current is not None:
        deltas.append(("post", post_id, f"{current.value}_count", +1))
    return deltas


def _reaction_response(current: ReactionType | None, message: str):
    value = current.value if current else None
    return SuccessResponse(
        data={
            "reaction": value,
            "is_liked": current == ReactionType.like,
            "is_disliked": current == ReactionType.dislike,
        },
        message=message,
        status_code=200,
    )


def _set_reaction(
    session_user_id: int,
    post_id: int,
    reaction: ReactionType | None,
    only_remove: ReactionType | None = None,
):
    """
    Put the user's reaction on a post into a given state, atomically.

    reaction=like/dislike : add it, or switch from the other one
    reaction=None         : remove `only_remove` if that's what the user holds

    Idempotent: repeating a request changes nothing and emits no delta. The
    previous state comes from the row the statement changed (INSERT ... ON
    CONFLICT DO NOTHING / SELECT FOR UPDATE / DELETE RETURNING), so two
    concurrent requests can't both count the same transition.
    """
    session = SessionLocal()
    try:
        _get_reactable_post(session, post_id, session_user_id)
        previous: ReactionType | None
        if reaction is None:
            previous = session.scalar(
                delete(Likes)
                .where(
                    Likes.user_id == session_user_id,
                    Likes.post_id == post_id,
                    Likes.reaction == only_remove,
                )
                .returning(Likes.reaction)
            )
            current = None
            if previous is None:
                # Nothing to remove; report the state the user actually holds
                current = session.scalar(
                    select(Likes.reaction).where(
                        Likes.user_id == session_user_id, Likes.post_id == post_id
                    )
                )
                previous = current
        else:
            inserted = session.scalar(
                pg_insert(Likes)
                .values(
                    user_id=session_user_id,
                    post_id=post_id,
                    reaction=reaction,
                    created_at=datetime_utc(),
                    updated_at=datetime_utc(),
                )
                .on_conflict_do_nothing(constraint="uq_likes_user_post")
                .returning(Likes.id)
            )
            if inserted is not None:
                previous = None
            else:
                previous = session.scalar(
                    select(Likes.reaction)
                    .where(Likes.user_id == session_user_id, Likes.post_id == post_id)
                    .with_for_update()
                )
                if previous != reaction:
                    session.execute(
                        update(Likes)
                        .where(
                            Likes.user_id == session_user_id, Likes.post_id == post_id
                        )
                        .values(reaction=reaction, updated_at=datetime_utc())
                    )
            current = reaction

        staged = [
            counter_service.stage_deltas(
                session, _reaction_deltas(post_id, previous, current)
            )
        ]
        if current == ReactionType.like and previous != ReactionType.like:
            # Deduped per (post, liker): toggling doesn't spam the owner
            staged.append(
                outbox.stage(
                    session,
                    "notifications.like",
                    {"post_id": post_id, "session_user_id": session_user_id},
                )
            )
        _commit_and_publish(session, staged)
        if previous != current:
            _invalidate_post_caches(post_id, viewer_ids=(session_user_id,), feed=False)

        if current == reaction and reaction is not None:
            message = f"Post {reaction.value}d successfully"
        elif current is None and previous is not None:
            message = "Post reaction removed successfully"
        else:
            message = "Post reaction unchanged"
        return _reaction_response(current, message)
    except AppError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError("Error while updating post reaction") from e
    finally:
        session.close()


def _post_toggle_like(session_user_id: int, post_id: int):
    """Backward-compatible toggle: like if not liked, otherwise remove the like."""
    session = SessionLocal()
    try:
        current = session.scalar(
            select(Likes.reaction).where(
                Likes.user_id == session_user_id, Likes.post_id == post_id
            )
        )
    finally:
        session.close()
    if current == ReactionType.like:
        return _set_reaction(session_user_id, post_id, None, ReactionType.like)
    return _set_reaction(session_user_id, post_id, ReactionType.like)


def _set_bookmark(session_user_id: int, post_id: int, bookmarked: bool):
    """Idempotently add or remove a bookmark."""
    session = SessionLocal()
    try:
        _get_reactable_post(session, post_id, session_user_id)
        if bookmarked:
            changed = session.scalar(
                pg_insert(Bookmark)
                .values(
                    user_id=session_user_id, post_id=post_id, created_at=datetime_utc()
                )
                .on_conflict_do_nothing(constraint="uq_bookmark_user_post")
                .returning(Bookmark.id)
            )
        else:
            changed = session.scalar(
                delete(Bookmark)
                .where(Bookmark.user_id == session_user_id, Bookmark.post_id == post_id)
                .returning(Bookmark.id)
            )
        staged = []
        if changed is not None:
            staged.append(
                counter_service.stage_deltas(
                    session,
                    [("post", post_id, "bookmark_count", 1 if bookmarked else -1)],
                )
            )
        _commit_and_publish(session, staged)
        if changed is not None:
            _invalidate_post_caches(post_id, viewer_ids=(session_user_id,), feed=False)
        return SuccessResponse(
            data={"is_bookmarked": bookmarked},
            message="Post bookmarked successfully"
            if bookmarked
            else "Post bookmark removed successfully",
            status_code=201 if bookmarked and changed is not None else 200,
        )
    except AppError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError("Error while bookmarking post") from e
    finally:
        session.close()


def _post_toggle_bookmark(session_user_id: int, post_id: int):
    """Backward-compatible toggle."""
    session = SessionLocal()
    try:
        has = session.scalar(
            select(Bookmark.id).where(
                Bookmark.user_id == session_user_id, Bookmark.post_id == post_id
            )
        )
    finally:
        session.close()
    return _set_bookmark(session_user_id, post_id, has is None)


def _delete_post(post_id: int, session_user_id: int):
    session = SessionLocal()
    try:
        # The conditional UPDATE is the check-and-set: a second delete (or a
        # concurrent one) matches nothing, so counters are decremented once.
        deleted = session.execute(
            update(Posts)
            .where(
                Posts.id == post_id,
                Posts.user_id == session_user_id,
                Posts.is_deleted.is_(False),
            )
            .values(
                is_deleted=True,
                deleted_at=datetime_utc(),
            )
            .returning(
                Posts.user_id, Posts.is_reply, Posts.parent_post_id, Posts.visibility
            )
        ).first()
        if deleted is None:
            owned = session.scalar(
                select(Posts.id).where(
                    Posts.id == post_id, Posts.user_id == session_user_id
                )
            )
            if not owned:
                raise UnAuthorizedError(
                    "You do not have permission to delete this post"
                )
            session.rollback()
            return  # already deleted
        staged = [
            counter_service.stage_deltas(session, _parent_counter_deltas(deleted, -1))
        ]
        _commit_and_publish(session, staged)
        # Drop cached copies of this post and the lists that show it
        _invalidate_post_caches(
            post_id, deleted.parent_post_id, viewer_ids=(session_user_id,)
        )
    except AppError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError("Error while deleting post") from e
    finally:
        session.close()


def _set_repost(post_id: int, session_user_id: int, reposted: bool):
    """Idempotently add or remove a repost."""
    session = SessionLocal()
    try:
        _get_reactable_post(session, post_id, session_user_id)
        if reposted:
            changed = session.scalar(
                pg_insert(Reposts)
                .values(
                    user_id=session_user_id, post_id=post_id, created_at=datetime_utc()
                )
                .on_conflict_do_nothing(constraint="uq_reposts_user_post")
                .returning(Reposts.id)
            )
        else:
            changed = session.scalar(
                delete(Reposts)
                .where(Reposts.user_id == session_user_id, Reposts.post_id == post_id)
                .returning(Reposts.id)
            )
        staged = []
        if changed is not None:
            staged.append(
                counter_service.stage_deltas(
                    session, [("post", post_id, "repost_count", 1 if reposted else -1)]
                )
            )
            if reposted:
                # Was sent when a repost was *removed*; now sent when one is made
                staged.append(
                    outbox.stage(
                        session,
                        "notifications.repost",
                        {"post_id": post_id, "session_user_id": session_user_id},
                    )
                )
        _commit_and_publish(session, staged)
        if changed is not None:
            _invalidate_post_caches(post_id, viewer_ids=(session_user_id,), feed=False)
        return SuccessResponse(
            data={"is_reposted": reposted},
            message="Post reposted successfully"
            if reposted
            else "Post repost removed successfully",
            status_code=201 if reposted and changed is not None else 200,
        )
    except AppError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError("Error while reposting post") from e
    finally:
        session.close()


def _repost_post(post_id: int, session_user_id: int):
    """Backward-compatible toggle."""
    session = SessionLocal()
    try:
        has = session.scalar(
            select(Reposts.id).where(
                Reposts.user_id == session_user_id, Reposts.post_id == post_id
            )
        )
    finally:
        session.close()
    return _set_repost(post_id, session_user_id, has is None)


def _update_post(
    post_id: int,
    session_user_id: int,
    title: str | None = None,
    tags: str | list[str] | None = None,
    age_rating: str | AgeRating | None = None,
    category: int | None = None,
    visibility: bool | None = None,
):
    session = SessionLocal()
    try:
        # Lock the row so a concurrent visibility change can't double count
        post = (
            session.query(Posts)
            .filter(Posts.id == post_id, Posts.is_deleted.is_(False))
            .with_for_update()
            .first()
        )
        if not post or post.user_id != session_user_id:
            raise UnAuthorizedError("You do not have permission to update this post")

        update_value = {}
        if title:
            update_value["text"] = title
        if tags:
            # Accept a list of tags as well as a plain string
            update_value["tags"] = json.dumps(tags) if isinstance(tags, list) else tags
        if age_rating:
            # The enum is stored by member name ("pg13" / "nsfw"), so "NSFW" -> "nsfw"
            value = age_rating.lower() if isinstance(age_rating, str) else age_rating
            if isinstance(value, str) and value not in AgeRating.__members__:
                raise BadRequestError("Invalid age_rating")
            update_value["age_rating"] = value
        if category:
            update_value["category"] = category
        if visibility is not None:
            if not isinstance(visibility, bool):
                raise BadRequestError("visibility must be a boolean")
            update_value["visibility"] = visibility
        if not update_value:
            raise BadRequestError("Nothing to update")

        staged = []
        if (
            visibility is not None
            and visibility != post.visibility
            and post.parent_post_id
        ):
            # A reply/quote only counts on its parent while public
            field = "reply_count" if post.is_reply else "quote_count"
            staged.append(
                counter_service.stage_deltas(
                    session,
                    [("post", post.parent_post_id, field, 1 if visibility else -1)],
                )
            )
        parent_post_id = post.parent_post_id
        session.execute(update(Posts).where(Posts.id == post_id).values(update_value))
        _commit_and_publish(session, staged)
        # Drop cached copies of this post and the lists that show it
        _invalidate_post_caches(post_id, parent_post_id)
    except AppError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError("Error while updating post") from e
    finally:
        session.close()


def _user_posts(
    username: str,
    session_user_id: int | None = None,
    category: int | None = None,
    order_by: str = "latest",
    look_for: str = "posts",
    limit: int = 10,
    offset: int = 0,
):
    """
    Check if user is logged and session_user_id = username then fetch private posts too
    if user is logged but session_user_id != username then fetch public posts only
    else fetch public posts only
    """
    if look_for not in [
        "posts",
        "replied_posts",
        "bookmarked_posts",
        "liked_posts",
        "template_posts",
    ]:
        raise BadRequestError("Invalid look_for value")

    redis_key = cache.cache_key(
        "user_posts",
        ("feed", f"viewer:{session_user_id}"),
        username,
        look_for,
        session_user_id,
        category,
        order_by,
        limit,
        offset,
    )
    cached_result = cache.get(redis_key)
    if cached_result:
        Log.info(f"Cache hit for user_posts: {redis_key}")
        return SuccessResponse(
            data=json.loads(cached_result),
            message="Fetched user's post",
            status_code=200,
        )

    session = SessionLocal()
    try:
        # Never return soft-deleted posts. Anonymous viewers see public posts only,
        # logged in viewers see public posts plus the posts they own.
        conditions = [Posts.is_deleted.is_(False)]
        if not session_user_id:
            conditions.append(Posts.visibility)
        else:
            conditions.append(
                or_(Posts.visibility.is_(True), Posts.user_id == session_user_id)
            )

        user = session.query(Users).where(Users.username == username).first()
        if not user:
            raise ResourceNotFoundError("User not found")
        if user.account_status == AccountStatus.suspended:
            raise ForbiddenError("Account is suspended")
        if user.account_status == AccountStatus.deleted:
            raise ForbiddenError("Account is deleted")
        if user.account_status == AccountStatus.banned:
            raise ForbiddenError("Account is banned")

        join_model = None
        join_conditions = None

        if look_for == "bookmarked_posts":
            join_model = Bookmark
            join_conditions = Posts.id == Bookmark.post_id
            conditions.append(Bookmark.user_id == user.id)
        elif look_for == "liked_posts":
            join_model = Likes
            join_conditions = Posts.id == Likes.post_id
            conditions.append(Likes.user_id == user.id)
            # The likes table also holds dislikes now
            conditions.append(Likes.reaction == ReactionType.like)
        elif look_for == "template_posts":
            conditions.append(Posts.user_id == user.id)
            conditions.append(Posts.is_template.is_(True))
        elif look_for == "replied_posts":
            conditions.append(Posts.user_id == user.id)
            conditions.append(Posts.is_reply.is_(True))
        else:
            # Only for posts where username's id matchs
            conditions.append(Users.id == user.id)
            conditions.append(Posts.is_reply.is_(False))

        posts = _query_posts(
            conditions=conditions,
            offset=offset,
            limit=limit,
            order_by=order_by,
            session_user_id=session_user_id,
            join_model=join_model,
            join_conditions=join_conditions,
        )
        cache.put(redis_key, json.dumps(posts), LIST_CACHE_TTL)
        Log.info(f"Cache miss for user_posts: {redis_key}")
        return SuccessResponse(
            data=posts, message="Fetched user's post", status_code=200
        )
    except AppError:
        raise
    except Exception as e:
        raise InternalServerError("Error while fetching user's posts") from e
    finally:
        session.close()


def _get_post_media(
    post_id: int,
) -> tuple[str, str, str, str] | None:
    session = SessionLocal()
    try:
        post = (
            session.query(
                Posts.text,
                Posts.media_url,
                Posts.media_public_id,
                Posts.file_extension,
            )
            .filter(Posts.id == post_id, Posts.is_deleted.is_(False))
            .first()
        )
        if not post:
            return None
        return tuple(post)
    except Exception as e:
        raise InternalServerError("Error while fetching post media url") from e
    finally:
        session.close()


def _get_post_by_id(
    post_id: int,
    session_user_id: int | None = None,
):
    redis_key = cache.cache_key(
        "post",
        ("feed", f"post:{post_id}", f"viewer:{session_user_id}"),
        post_id,
        session_user_id,
    )
    post = cache.get(redis_key)
    if post:
        Log.info(f"Redis hit for post id: {post_id}")
        return SuccessResponse(
            message="Post retrieved successfully",
            data=json.loads(post),
            status_code=200,
        )
    session = SessionLocal()
    try:
        conditions = [Posts.id == post_id, Posts.is_deleted.is_(False)]

        # Check post visibility
        if session_user_id:
            post = (
                session.query(Posts.user_id, Posts.visibility)
                .where(Posts.id == post_id, Posts.is_deleted.is_(False))
                .first()
            )
            if not post:
                raise ResourceNotFoundError("Post not found")
            # Owners see their private posts
            # Note : implement superadmin and moderator can access private post for enquiry
            if post.user_id != session_user_id and not post.visibility:
                raise ForbiddenError("Post is private")
        else:
            conditions.append(Posts.visibility.is_(True))

        posts = _query_posts(conditions=conditions, session_user_id=session_user_id)
        Log.info(f"Redis miss for post id: {post_id}")
        if not posts:
            raise ResourceNotFoundError("Post not found")
        cache.put(redis_key, json.dumps(posts[0]), POST_CACHE_TTL)
        return SuccessResponse(
            message="Post retrieved successfully",
            data=posts[0],
            status_code=200,
        )
    except AppError:
        raise
    except Exception as e:
        raise InternalServerError("Error while fetching posts by id") from e
    finally:
        session.close()


def _get_post_replies(
    post_id: int,
    session_user_id: int | None = None,
    limit: int = 10,
    offset: int = 0,
):
    redis_key = cache.cache_key(
        "post_replies",
        ("feed", f"post:{post_id}", f"viewer:{session_user_id}"),
        post_id,
        offset,
        limit,
        session_user_id,
    )
    replies = cache.get(redis_key)
    if replies:
        Log.info(f"Redis hit for post replies :{post_id}")
        return SuccessResponse(
            message="Post retrieved successfully",
            data=json.loads(replies),
            status_code=200,
        )

    try:
        conditions = [
            Posts.parent_post_id == post_id,
            Posts.is_deleted.is_(False),
            Posts.visibility.is_(True),  # Fetch only public posts
            Posts.is_reply.is_(True),
        ]
        replies = _query_posts(
            conditions=conditions,
            offset=offset,
            limit=limit,
            session_user_id=session_user_id,
        )
        cache.put(redis_key, json.dumps(replies), LIST_CACHE_TTL)
        Log.info(f"Redis: miss replies for post :{post_id}")
        return SuccessResponse(
            message="Post retrieved successfully",
            data=replies,
            status_code=200,
        )
    except AppError:
        raise
    except Exception as e:
        raise InternalServerError("Error while fetching posts by id") from e


def _report_post(session_user_id: int, post_id: int, reason: str):
    session = SessionLocal()
    try:
        if not session.scalar(select(Posts.id).where(Posts.id == post_id)):
            raise ResourceNotFoundError("Post not found")
        post = ReportedPosts(
            reported_by=session_user_id, post_id=post_id, description=reason
        )
        session.add(post)
        session.commit()

        return SuccessResponse(
            data={}, message="Post reported successfully", status_code=201
        )
    except AppError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError("Error while reporting post") from e
    finally:
        session.close()


def _require_public_post(post_id: int) -> None:
    session = SessionLocal()
    try:
        exists_ = session.scalar(
            select(Posts.id).where(
                Posts.id == post_id,
                Posts.visibility.is_(True),
                Posts.is_deleted.is_(False),
            )
        )
    finally:
        session.close()
    if not exists_:
        raise ResourceNotFoundError("Post not found")


def _get_post_liked_users(
    post_id: int,
    session_user_id: int | None = None,
    limit: int = 10,
    offset: int = 0,
):
    _require_public_post(post_id)
    return _fetch_post_users(
        post_id,
        Likes,
        Users.id == Likes.user_id,
        [Likes.post_id == post_id, Likes.reaction == ReactionType.like],
        session_user_id,
        limit,
        offset,
    )


def _get_post_reposted_users(
    post_id: int,
    session_user_id: int | None = None,
    limit: int = 10,
    offset: int = 0,
):
    _require_public_post(post_id)
    return _fetch_post_users(
        post_id,
        Reposts,
        Users.id == Reposts.user_id,
        [Reposts.post_id == post_id],
        session_user_id,
        limit,
        offset,
    )


def _get_post_reqouted_users(
    post_id: int,
    session_user_id: int | None = None,
    limit: int = 10,
    offset: int = 0,
):
    where_condition = [
        Posts.parent_post_id == post_id,
        Posts.visibility.is_(True),
        Posts.is_reply.is_(False),
        Posts.is_deleted.is_(False),
    ]
    return _fetch_post_users(
        post_id,
        Posts,
        Users.id == Posts.user_id,
        where_condition,
        session_user_id,
        limit,
        offset,
    )


def _get_post_bookmarked_users(
    post_id: int,
    session_user_id: int | None = None,
    limit: int = 10,
    offset: int = 0,
):
    _require_public_post(post_id)
    return _fetch_post_users(
        post_id,
        Bookmark,
        Users.id == Bookmark.user_id,
        [Bookmark.post_id == post_id],
        session_user_id,
        limit,
        offset,
    )


def _fetch_post_users(
    post_id: int,
    join_model,
    join_condition,
    where_condition,
    session_user_id: int | None,
    limit: int = 10,
    offset: int = 0,
):
    start = time.perf_counter()
    redis_key = cache.cache_key(
        "post-users",
        (f"post:{post_id}", f"viewer:{session_user_id}"),
        request.path,
        limit,
        offset,
        session_user_id,
    )
    cached_data = cache.get(redis_key)
    if cached_data:
        Log.info(
            f"Redis hit post's interected users: {(time.perf_counter() - start) * 1000:.2f} ms"
        )
        return SuccessResponse(
            data=json.loads(cached_data), message="Fetched data", status_code=200
        )
    session = SessionLocal()
    try:
        stmt = (
            (
                select(
                    Users.id,
                    Users.username,
                    Users.name,
                    Profile.media_url,
                    Profile.media_public_id,
                    Profile.file_extension,
                    Profile.file_type,
                    select(Follower)
                    .where(
                        Follower.user_id == Users.id,
                        Follower.follower_id == session_user_id,
                    )
                    .exists()
                    .label("is_following")
                    if session_user_id
                    else literal(False).label("is_following"),
                )
                .join_from(Users, Profile, Users.id == Profile.user_id)
                .join_from(Users, join_model, join_condition)
            )
            .where(*where_condition)
            .order_by(Users.id)
            .limit(limit)
            .offset(offset)
        )
        result = session.execute(stmt).all()

        Log.info(
            f"DB miss post's interected users: {(time.perf_counter() - start) * 1000:.2f} ms"
        )
        fetched_users = [
            {
                "user_id": user.id,
                "username": user.username,
                "name": user.name,
                "profile_img_url": user.media_url
                if USE_CLOUDINARY_STORAGE
                else f"{Settings.API_ROOT_URL or (request.host_url)[:-1]}{url_for('return_assets.serve_image', filename=fname(user.media_public_id, user.file_extension))}",
                "file_extension": user.file_extension,
                "file_type": user.file_type,
                "is_following": user.is_following,
            }
            for user in result
        ]
        cache.put(redis_key, json.dumps(fetched_users), POST_USERS_CACHE_TTL)
        return SuccessResponse(
            data=fetched_users, message="Fetched data", status_code=200
        )
    finally:
        session.close()


def _mark_post_as_template(
    session_user_id: int, post_id: int, is_template: bool | None = None
):
    """Set (True/False) or toggle (None) the meme-template flag."""
    session = SessionLocal()
    try:
        post = (
            session.query(Posts)
            .filter_by(id=post_id, user_id=session_user_id, is_deleted=False)
            .first()
        )
        if not post:
            raise ResourceNotFoundError("Post not found")
        post.is_template = (
            (not post.is_template) if is_template is None else is_template
        )
        session.commit()
        session.refresh(post)
        _invalidate_post_caches(post_id)

        return SuccessResponse(
            data={"is_template": post.is_template},
            message="Post marked as template"
            if post.is_template
            else "Post unmarked as template",
            status_code=200,
        )
    except AppError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError("Error while marking post as template") from e
    finally:
        session.close()
