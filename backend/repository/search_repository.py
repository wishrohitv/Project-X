from database import SessionLocal
from models import (
    AccountStatus,
    BlockedUsers,
    Follower,
    Likes,
    Posts,
    Profile,
    ReactionType,
    Reposts,
    Users,
)
from modules import (
    TSVECTOR,
    USE_CLOUDINARY_STORAGE,
    aliased,
    and_,
    datetime,
    exists,
    func,
    literal,
    or_,
    request,
    select,
    text,
    timedelta,
    timezone,
    url_for,
)
from settings import Settings
from utils import BadRequestError, InternalServerError, SuccessResponse, fname

from .feed_repository import _query_posts


def _search_by_users(
    text: str,
    session_user_id: int | None,
    limit: int = 10,
    offset: int = 0,
):
    session = SessionLocal()
    value = f"%{text}%"
    try:
        stmt = (
            select(
                Users.username,
                Users.name,
                Profile.media_url,
                Profile.media_public_id,
                Profile.file_extension,
                exists(
                    select(1).where(
                        Follower.follower_id == session_user_id,
                        Follower.user_id == Users.id,
                    )
                ).label("is_following"),
                Users.id.label("user_id"),
            )
            .join(Profile, Users.id == Profile.user_id)
            .where(or_(Users.username.ilike(value), Users.name.ilike(value)))
            .limit(limit)
            .offset(offset)
        )
        result = session.execute(stmt).all()
        matched_users = [
            {
                "user_id": user.user_id,
                "username": user[0],
                "name": user[1],
                "profile_img_url": user[2]
                if USE_CLOUDINARY_STORAGE
                else f"{Settings.API_ROOT_URL or (request.host_url)[:-1]}{url_for('return_assets.serve_image', filename=fname(user[3], user[4]))}",
                "is_following": user[5],
            }
            for user in result
        ]

        return SuccessResponse(data=matched_users)
    except Exception as e:
        raise InternalServerError("Error while searching by users") from e
    finally:
        session.close()


def _search_by_posts(
    text: str,
    limit: int = 10,
    offset: int = 0,
    session_user_id: int | None = None,
):
    session = SessionLocal()
    value = f"%{text}%"
    try:
        # Only public, non-deleted original posts (no replies)
        conditions = [
            or_(Posts.text.ilike(value), Posts.tags.ilike(value)),
            Posts.is_deleted.is_(False),
            Posts.visibility.is_(True),
            Posts.is_reply.is_(False),
        ]
        posts = _query_posts(
            conditions=conditions,
            category=[],
            offset=offset,
            limit=limit,
            session_user_id=session_user_id,
        )

        return SuccessResponse(data=posts, message="Posts fetched successfully")
    except Exception as e:
        raise InternalServerError("Error while searching by posts") from e
    finally:
        session.close()


def _search_prediction(text: str):
    # Text can username or name
    value = f"%{text}%"
    session = SessionLocal()
    try:
        stmt = (
            select(
                Users.username,
                Users.name,
                Profile.media_url,
                Profile.media_public_id,
                Profile.file_extension,
                Users.id.label("user_id"),
            )
            .outerjoin(Profile, Users.id == Profile.user_id)
            .where(or_(Users.username.ilike(value), Users.name.ilike(value)))
            .limit(20)
        )
        result = session.execute(stmt).all()
        matched_users = [
            {
                "user_id": user.user_id,
                "username": user[0],
                "name": user[1],
                "profile_img_url": user[2]
                if USE_CLOUDINARY_STORAGE
                else f"{Settings.API_ROOT_URL or (request.host_url)[:-1]}{url_for('return_assets.serve_image', filename=fname(user[3], user[4]))}",
            }
            for user in result
        ]

        return SuccessResponse(
            data=matched_users, message="Fetch data successfully", status_code=200
        )
    except Exception as e:
        raise InternalServerError("Error while predicting search") from e
    finally:
        session.close()


def _trending_hashtags():
    session = SessionLocal()
    try:
        # Real hashtags (#word) from public, non-deleted posts, returned without '#'.
        # The regex is bound as a parameter: inside a text() literal, ':alnum' would
        # be parsed by SQLAlchemy as a bind parameter.
        stmt = """
        SELECT lower(m[1]) AS word, COUNT(*) AS occur
        FROM posts p, LATERAL regexp_matches(p.text, :hashtag_pattern, 'g') AS m
        WHERE p.is_deleted IS FALSE AND p.visibility IS TRUE AND p.text IS NOT NULL
        GROUP BY 1
        ORDER BY occur DESC, word ASC
        LIMIT 20
        """
        result = session.execute(
            text(stmt), {"hashtag_pattern": "#([[:alnum:]_]+)"}
        ).all()

        trending_hashtags = [{"word": row[0], "occur": row[1]} for row in result]
        return SuccessResponse(
            data=trending_hashtags, message="Fetch data successfully", status_code=200
        )
    except Exception as e:
        raise InternalServerError("Error while fetching trending hashtags") from e
    finally:
        session.close()


def _posts_by_hashtag(
    hashtag: str,
    limit: int = 10,
    offset: int = 0,
    session_user_id: int | None = None,
):
    # Clients may send the tag with its leading '#'
    tag = hashtag.removeprefix("#")
    return _search_by_posts(tag, limit, offset, session_user_id)


# How far back "trending" looks, and how much each kind of activity counts.
TRENDING_PEOPLE_DAYS = 7
_NEW_FOLLOWER_WEIGHT = 3
_RESPONSE_WEIGHT = 2  # replies and quotes from other people
_REPOST_WEIGHT = 2
_LIKE_WEIGHT = 1


def _trending_people_rows(session, session_user_id: int | None, limit: int):
    """Active, verified people ranked by what they got from others in the last
    TRENDING_PEOPLE_DAYS days: new followers, replies and quotes, reposts and
    likes on their public posts. Ties go to the most followed. Signed-in
    viewers don't see themselves or accounts blocked either way.
    """
    since = datetime.now(timezone.utc) - timedelta(days=TRENDING_PEOPLE_DAYS)

    new_followers = (
        select(Follower.user_id.label("user_id"), func.count().label("n"))
        .where(Follower.created_at >= since)
        .group_by(Follower.user_id)
        .subquery()
    )
    liked = aliased(Posts)
    likes_received = (
        select(liked.user_id.label("user_id"), func.count().label("n"))
        .select_from(Likes)
        .join(liked, liked.id == Likes.post_id)
        .where(
            # A dislike switched to a like counts from the switch
            func.coalesce(Likes.updated_at, Likes.created_at) >= since,
            Likes.reaction == ReactionType.like,  # dislikes don't make anyone trend
            Likes.user_id != liked.user_id,
            liked.is_deleted.is_(False),
            liked.visibility.is_(True),
        )
        .group_by(liked.user_id)
        .subquery()
    )

    reposted = aliased(Posts)
    reposts_received = (
        select(reposted.user_id.label("user_id"), func.count().label("n"))
        .select_from(Reposts)
        .join(reposted, reposted.id == Reposts.post_id)
        .where(
            Reposts.created_at >= since,
            Reposts.user_id != reposted.user_id,
            reposted.is_deleted.is_(False),
            reposted.visibility.is_(True),
        )
        .group_by(reposted.user_id)
        .subquery()
    )

    response = aliased(Posts)
    parent = aliased(Posts)
    responses_received = (
        select(parent.user_id.label("user_id"), func.count().label("n"))
        .select_from(response)
        .join(parent, parent.id == response.parent_post_id)
        .where(
            response.created_at >= since,
            response.user_id != parent.user_id,
            response.is_deleted.is_(False),
            response.visibility.is_(True),
            parent.is_deleted.is_(False),
        )
        .group_by(parent.user_id)
        .subquery()
    )

    score = (
        _NEW_FOLLOWER_WEIGHT * func.coalesce(new_followers.c.n, 0)
        + _RESPONSE_WEIGHT * func.coalesce(responses_received.c.n, 0)
        + _REPOST_WEIGHT * func.coalesce(reposts_received.c.n, 0)
        + _LIKE_WEIGHT * func.coalesce(likes_received.c.n, 0)
    ).label("score")
    # Denormalized column instead of a GROUP BY over the whole follower table
    follower_count = func.coalesce(Profile.follower_count, 0).label("follower_count")

    if session_user_id:
        is_following = exists(
            select(1).where(
                Follower.follower_id == session_user_id,
                Follower.user_id == Users.id,
            )
        ).label("is_following")
    else:
        is_following = literal(False).label("is_following")

    stmt = (
        select(
            Users.id.label("user_id"),
            Users.username,
            Users.name,
            Profile.media_url,
            Profile.media_public_id,
            Profile.file_extension,
            is_following,
            score,
            follower_count,
        )
        .select_from(Users)
        .outerjoin(Profile, Profile.user_id == Users.id)
        .outerjoin(new_followers, new_followers.c.user_id == Users.id)
        .outerjoin(likes_received, likes_received.c.user_id == Users.id)
        .outerjoin(reposts_received, reposts_received.c.user_id == Users.id)
        .outerjoin(responses_received, responses_received.c.user_id == Users.id)
        .where(
            Users.account_status == AccountStatus.active,
            Users.is_verified.is_(True),
        )
        .order_by(score.desc(), follower_count.desc(), Users.id.desc())
        .limit(limit)
    )
    if session_user_id:
        stmt = stmt.where(
            Users.id != session_user_id,
            ~exists(
                select(1).where(
                    or_(
                        and_(
                            BlockedUsers.user_id == session_user_id,
                            BlockedUsers.blocked_to == Users.id,
                        ),
                        and_(
                            BlockedUsers.user_id == Users.id,
                            BlockedUsers.blocked_to == session_user_id,
                        ),
                    )
                )
            ),
        )
    return session.execute(stmt).all()


def _trending_people(session_user_id: int | None, limit: int = 5):
    session = SessionLocal()
    try:
        rows = _trending_people_rows(session, session_user_id, limit)
        people = [
            {
                "user_id": row.user_id,
                "username": row.username,
                "name": row.name,
                "profile_img_url": row.media_url
                if USE_CLOUDINARY_STORAGE
                else f"{Settings.API_ROOT_URL or (request.host_url)[:-1]}{url_for('return_assets.serve_image', filename=fname(row.media_public_id, row.file_extension))}",
                "is_following": bool(row.is_following),
            }
            for row in rows
        ]
        return SuccessResponse(data=people, message="Fetch data successfully")
    except Exception as e:
        raise InternalServerError("Error while fetching trending people") from e
    finally:
        session.close()
