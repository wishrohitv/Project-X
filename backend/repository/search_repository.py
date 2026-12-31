from database import SessionLocal
from models import Follower, Posts, Profile, Users
from modules import (
    TSVECTOR,
    USE_CLOUDINARY_STORAGE,
    and_,
    exists,
    func,
    or_,
    request,
    select,
    text,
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
