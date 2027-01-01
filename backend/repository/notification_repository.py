from database import SessionLocal
from models import Notifications, Profile, Users
from models.enums import NotificationType
from modules import (
    USE_CLOUDINARY_STORAGE,
    func,
    json,
    logging,
    or_,
    request,
    select,
    url_for,
)
from settings import Settings
from sqlalchemy.dialects.postgresql import insert as pg_insert
from utils import cache
from utils import (
    AppError,
    BadRequestError,
    ConflictError,
    InternalServerError,
    SuccessResponse,
    datetime_utc,
    fname,
)

Log = logging.getLogger(__name__)


def _create_notifications(rows: list[dict]) -> list[dict]:
    """
    Insert notifications in one statement. Rows whose dedupe_key already
    exists are skipped. Returns the rows actually inserted (id, user_id,
    type, notice), so callers push live events only for new ones.
    """
    if not rows:
        return []
    session = SessionLocal()
    try:
        now = datetime_utc()
        values = [
            {
                "user_id": r.get("user_id"),
                "author_user_id": r.get("author_user_id"),
                "type": r["type"],
                "notice": r.get("notice"),
                "dedupe_key": r.get("dedupe_key"),
                "created_at": now,
                "updated_at": now,
            }
            for r in rows
        ]
        result = session.execute(
            pg_insert(Notifications)
            .values(values)
            .on_conflict_do_nothing(constraint="uq_notifications_dedupe_key")
            .returning(
                Notifications.id,
                Notifications.user_id,
                Notifications.type,
                Notifications.notice,
            )
        )
        inserted = [dict(r._mapping) for r in result]
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    cache.bump(*{f"notifications:{r['user_id']}" for r in inserted if r["user_id"]})
    return inserted


def _create_notification(
    user_id: int | None,
    author_user_id: int | None,
    notice: dict[str, str | int] | None,
    type: NotificationType,
    dedupe_key: str | None = None,
):
    return _create_notifications(
        [
            {
                "user_id": user_id,
                "author_user_id": author_user_id,
                "notice": notice,
                "type": type,
                "dedupe_key": dedupe_key,
            }
        ]
    )


def _get_notifications(
    session_user_id: int, mention: bool = False, limit: int = 15, offset: int = 0
):
    redis_key = cache.cache_key(
        "notifications",
        (f"notifications:{session_user_id}",),
        session_user_id,
        offset,
        limit,
        f"mention:{mention}",
    )
    cached_result = cache.get(redis_key)
    if cached_result:
        Log.info("Redis cache hit for notifications")
        return SuccessResponse(
            data=json.loads(cached_result),
            message="Notification fetched successfully",
            status_code=200,
        )

    condition = [Notifications.deleted_at.is_(None)]
    if mention:
        condition.append(Notifications.type == NotificationType.mention)
        condition.append(
            Notifications.user_id == session_user_id,
        )
    else:
        condition.append(
            or_(
                Notifications.user_id == session_user_id,
                Notifications.user_id.is_(None),
            )
        )

    session = SessionLocal()
    try:
        result = (
            session.query(
                Notifications,
                Users.username,
                Profile.media_url,
                Profile.media_public_id,
                Profile.file_extension,
                Profile.file_type,
            )
            .outerjoin(Users, Users.id == Notifications.author_user_id)
            .outerjoin(Profile, Users.id == Profile.user_id)
            .filter(*condition)
            .order_by(Notifications.created_at.desc(), Notifications.id.desc())
            .offset(offset)
            .limit(limit)
            .all()
        )

        # An empty page is a normal result, not a 404
        notifications = [
            {
                "id": notice[0].id,
                "type": notice[0].type.value,
                "notice": notice[0].notice,
                "created_at": notice[0].created_at.isoformat(),
                "updated_at": notice[0].updated_at.isoformat(),
                "read_at": notice[0].read_at.isoformat()
                if notice[0].read_at is not None
                else notice[0].read_at,
                "user": {
                    "user_id": notice[0].author_user_id,
                    "username": notice.username,
                    "profile_img_url": notice.media_url
                    if USE_CLOUDINARY_STORAGE
                    else f"{Settings.API_ROOT_URL or (request.host_url)[:-1]}{url_for('return_assets.serve_image', filename=fname(notice.media_public_id, notice.file_extension))}",
                }
                if notice[0].author_user_id
                else None,
            }
            for notice in result
        ]
        Log.info("Redis cache miss for notifications")
        cache.put(redis_key, json.dumps(notifications), ttl=120)
        return SuccessResponse(
            data=notifications,
            message="Notification fetched successfully",
            status_code=200,
        )
    except AppError:
        raise
    except Exception as e:
        raise InternalServerError("Error while fetching notifications") from e
    finally:
        session.close()


def _track_notification_click(session_user_id: int, notification_id: int):
    session = SessionLocal()
    try:
        notification = (
            session.query(Notifications)
            .filter_by(user_id=session_user_id, id=notification_id)
            .first()
        )
        if not notification:
            raise BadRequestError("Invalid notification id")

        if notification.read_at:
            raise ConflictError("Notificatoin is already read")

        # Update the notification
        notification.read_at = datetime_utc()
        session.commit()
        cache.bump(f"notifications:{session_user_id}")

        return SuccessResponse(data={})
    except AppError:
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError("Error while updating notification") from e
    finally:
        session.close()


def _unread_count_notification(session_user_id: int):
    session = SessionLocal()
    try:
        stmt = select(func.count(Notifications.id)).filter_by(
            user_id=session_user_id, read_at=None, deleted_at=None
        )
        result = session.execute(stmt).scalar()
        return SuccessResponse(data={"count": result or 0})
    except AppError:
        raise
    except Exception as e:
        raise InternalServerError("Error while fetching notifications") from e
    finally:
        session.close()
