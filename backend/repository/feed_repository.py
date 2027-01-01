from database import SessionLocal
from models import (
    Bookmark,
    Follower,
    Likes,
    Posts,
    Profile,
    ReactionType,
    Reposts,
    Users,
)
from modules import (
    USE_CLOUDINARY_STORAGE,
    aliased,
    exists,
    json,
    literal,
    logging,
    request,
    select,
    url_for,
)
from settings import Settings
from utils import (
    AppError,
    InternalServerError,
    SuccessResponse,
    cache,
    fname,
)

Log = logging.getLogger(__name__)

FEED_CACHE_TTL = 100  # seconds


def _invalidate_post_caches(
    *post_ids: int | None,
    viewer_ids: tuple[int | None, ...] = (),
    feed: bool = True,
) -> None:
    """
    Invalidate cached feeds and post lists after a write. O(1) per scope
    (version bump) instead of the old SCAN over the whole keyspace.

    - feed: content changed (post created, edited, deleted) -> every feed/list
    - post_ids: that post's detail, replies and interacted-user lists
    - viewer_ids: per-viewer flags (is_liked, is_bookmarked ...) of these users
    """
    cache.bump(
        "feed" if feed else None,
        *(f"post:{p}" for p in post_ids if p),
        *(f"viewer:{v}" for v in viewer_ids if v),
    )


def _get_home_feed(
    offset: int = 0,
    limit: int = 10,
    category: list[int] = [],
    fetch_template: bool = False,
    session_user_id: int | None = None,
):
    redis_key = cache.cache_key(
        "home_feed",
        ("feed", f"viewer:{session_user_id}"),
        offset,
        limit,
        int(bool(fetch_template)),
        session_user_id,
    )
    cached_feed = cache.get(redis_key)
    if cached_feed:
        Log.info("Redis hit: returning cached home feed")
        return SuccessResponse(
            data=json.loads(cached_feed),
            message="Home feed fetched successfully",
            status_code=200,
        )

    try:
        # Fetch only public posts and isReply false
        conditions = [
            Posts.visibility,
            Posts.is_reply.is_(False),
            Posts.is_deleted.is_(False),
        ]
        if fetch_template:
            conditions.append(Posts.is_template.is_(True))
        feed = _query_posts(conditions, category, offset, limit, session_user_id)

        Log.info("Redis miss: fetching home feed from database")
        cache.put(redis_key, json.dumps(feed), FEED_CACHE_TTL)
        return SuccessResponse(
            data=feed, message="Home feed fetched successfully", status_code=200
        )
    except AppError:
        raise
    except Exception as e:
        raise InternalServerError("Error while fetching home feed") from e


def _get_home_feed_followings(
    session_user_id: int,
    offset: int = 0,
    limit: int = 10,
):
    redis_key = cache.cache_key(
        "home_feed_followings",
        ("feed", f"viewer:{session_user_id}"),
        session_user_id,
        offset,
        limit,
    )
    cached_feed = cache.get(redis_key)
    if cached_feed:
        Log.info("Redis hit: returning cached home feed")
        return SuccessResponse(
            data=json.loads(cached_feed),
            message="Home feed fetched successfully",
            status_code=200,
        )

    try:
        # Fetch only public posts and isReply false
        conditions = [
            Posts.visibility,
            Posts.is_reply.is_(False),
            Posts.is_deleted.is_(False),
            Follower.follower_id == session_user_id,
        ]
        feed = _query_posts(
            conditions=conditions,
            category=[],
            offset=offset,
            limit=limit,
            session_user_id=session_user_id,
            join_model=Follower,
            join_conditions=Follower.user_id == Users.id,
        )

        Log.info("Redis miss: fetching home feed from database")
        cache.put(redis_key, json.dumps(feed), FEED_CACHE_TTL)
        return SuccessResponse(
            data=feed, message="Home feed fetched successfully", status_code=200
        )
    except AppError:
        raise
    except Exception as e:
        raise InternalServerError("Error while fetching home feed") from e


def _viewer_columns(session_user_id: int | None):
    """The viewer's own reaction / bookmark / repost on each post."""
    if not session_user_id:
        return (
            literal(None).label("reaction"),
            literal(False).label("is_bookmarked"),
            literal(False).label("is_reposted"),
        )
    # (user_id, post_id) is unique on all three tables, so each lookup is one
    # index probe per row. Aliased: list queries also join these tables
    # (liked/bookmarked posts) and the subquery must not correlate to them.
    like, bookmark, repost = aliased(Likes), aliased(Bookmark), aliased(Reposts)
    reaction = (
        select(like.reaction)
        .where(like.post_id == Posts.id, like.user_id == session_user_id)
        .correlate(Posts)
        .scalar_subquery()
    )
    is_bookmarked = (
        exists()
        .where(bookmark.post_id == Posts.id, bookmark.user_id == session_user_id)
        .correlate(Posts)
    )
    is_reposted = (
        exists()
        .where(repost.post_id == Posts.id, repost.user_id == session_user_id)
        .correlate(Posts)
    )
    return (
        reaction.label("reaction"),
        is_bookmarked.label("is_bookmarked"),
        is_reposted.label("is_reposted"),
    )


def _serialize_post(row) -> dict:
    post: Posts = row.Posts
    reaction = row.reaction.value if row.reaction is not None else None
    base_url = Settings.API_ROOT_URL or (request.host_url)[:-1]
    return {
        "user": {
            "profile_img_url": row.media_url
            if USE_CLOUDINARY_STORAGE
            else f"{base_url}{url_for('return_assets.serve_image', filename=fname(row.media_public_id, row.file_extension))}",
            "username": row.username,
            "name": row.name,
            "user_id": post.user_id,
        },
        "post": {
            "post_id": post.id,
            "text": post.text,
            "tags": post.tags,
            "replying_to": post.replying_to,
            "file_type": post.file_type,
            "file_extension": post.file_extension,
            "visibility": post.visibility,
            # Replies don't expose their parent here
            "parent_post": post.parent_post_id if not post.is_reply else None,
            "created_at": post.created_at.isoformat(),
            "age_rating": post.age_rating.value,
            "category": post.category,
            "is_template": post.is_template,
            "post_media_url": post.media_url
            if USE_CLOUDINARY_STORAGE
            else f"{base_url}{url_for('return_assets.serve_post_media', filename=fname(post.media_public_id, post.file_extension, post=True))}",
            # Denormalized counters (eventually consistent, see ADR-001)
            "like_count": post.like_count,
            "dislike_count": post.dislike_count,
            "repost_count": post.repost_count,
            "bookmark_count": post.bookmark_count,
            "replies_count": post.reply_count,
            "quote_count": post.quote_count,
            # Viewer state
            "reaction": reaction,
            "is_liked": reaction == ReactionType.like.value,
            "is_disliked": reaction == ReactionType.dislike.value,
            "is_bookmarked": bool(row.is_bookmarked),
            "is_reposted": bool(row.is_reposted),
        },
    }


def _query_posts(
    conditions,
    category: list[str] = [],
    offset: int = 0,
    limit: int = 10,
    session_user_id: int | None = None,
    order_by: str = "latest",
    join_model=None,
    join_conditions=None,
):
    """
    Global feed, post and reply query. Counters come from the posts row, so a
    page costs one indexed query instead of six aggregate subqueries per post.
    """
    session = SessionLocal()
    try:
        stmt = (
            select(
                Users.username,
                Users.name,
                Posts,
                Profile.media_url,
                Profile.media_public_id,
                Profile.file_extension,
                *_viewer_columns(session_user_id),
            )
            .join_from(Users, Posts, Users.id == Posts.user_id)
            .outerjoin_from(Users, Profile, Profile.user_id == Users.id)
        )
        if join_model is not None:
            stmt = stmt.join_from(Users, join_model, join_conditions)
        stmt = stmt.where(*conditions)

        if order_by == "popular":
            ordering = (
                Posts.like_count.desc(),
                Posts.created_at.desc(),
                Posts.id.desc(),
            )
        else:
            # id breaks timestamp ties so offset pagination is stable
            ordering = (Posts.created_at.desc(), Posts.id.desc())

        stmt = stmt.order_by(*ordering).limit(limit).offset(offset)
        return [_serialize_post(row) for row in session.execute(stmt).all()]
    finally:
        session.close()
