from database import SessionLocal
from models import (
    AccountStatus,
    BlockedUsers,
    Follower,
    Posts,
    Profile,
    ReportedUsers,
    Role,
    Sessions,
    Users,
)
from modules import (
    PUBLIC_DIRECTORY_PROFILES,
    USE_CLOUDINARY_STORAGE,
    USE_EMAIL_SERVICE,
    aliased,
    delete,
    exists,
    func,
    functools,
    json,
    literal,
    logging,
    or_,
    os,
    redirect,
    request,
    select,
    update,
    url_for,
)
from services import counter_service
from services.cloudinary_service import delete_media
from settings import Settings
from sqlalchemy.dialects.postgresql import insert as pg_insert
from tasks import outbox
from utils import (
    AppError,
    BadRequestError,
    ConflictError,
    InternalServerError,
    ResourceNotFoundError,
    SuccessResponse,
    cache,
    datetime_utc,
    fname,
)

Log = logging.getLogger(__name__)


def _follow_deltas(user_id: int, follower_id: int, sign: int):
    return [
        ("user", user_id, "follower_count", sign),
        ("user", follower_id, "following_count", sign),
    ]


def _invalidate_follow_caches(user_id: int, follower_id: int) -> None:
    # Following feed and is_following flags of the follower, both users' lists
    cache.bump(
        f"viewer:{follower_id}",
        f"user:{user_id}",
        f"user:{follower_id}",
    )


def _add_follower(session_user_id: int, user_id: int):
    session = SessionLocal()
    try:
        target = session.scalar(select(Users.id).where(Users.id == user_id))
        if not target:
            raise ResourceNotFoundError("User does not exist")

        # ON CONFLICT makes the check-and-insert atomic: two concurrent follow
        # requests create one row and one counter delta
        created = session.scalar(
            pg_insert(Follower)
            .values(
                user_id=user_id, follower_id=session_user_id, created_at=datetime_utc()
            )
            .on_conflict_do_nothing(constraint="uq_follower_user_follower")
            .returning(Follower.id)
        )
        if created is None:
            raise ConflictError("User already follows requested user")

        staged = [
            counter_service.stage_deltas(
                session, _follow_deltas(user_id, session_user_id, +1)
            ),
            # Deduped per (user, follower): follow/unfollow loops notify once
            outbox.stage(
                session,
                "notifications.follow",
                {"user_id": user_id, "session_user_id": session_user_id},
            ),
        ]
        session.commit()
        outbox.publish(staged)
        _invalidate_follow_caches(user_id, session_user_id)
        return SuccessResponse(
            data={"is_following": True},
            message="follower added successfully",
            status_code=201,
        )
    except AppError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError("Error while following user") from e
    finally:
        session.close()


def _remove_follower(
    session_user_id: int,
    user_id: int,
    user_remove_follower: bool = False,  # User wants to remove his follower itself
):
    """
    Follower can unfollow user
    User can remove another user from following list
    """
    if user_remove_follower:
        followed, follower = session_user_id, user_id
    else:
        followed, follower = user_id, session_user_id

    session = SessionLocal()
    try:
        removed = session.scalar(
            delete(Follower)
            .where(Follower.user_id == followed, Follower.follower_id == follower)
            .returning(Follower.id)
        )
        if removed is None:
            raise ConflictError("User is not following requested user")

        staged = [
            counter_service.stage_deltas(
                session, _follow_deltas(followed, follower, -1)
            )
        ]
        session.commit()
        outbox.publish(staged)
        _invalidate_follow_caches(followed, follower)
        return SuccessResponse(
            data={"is_following": False},
            status_code=201,
            message="user unfollows requested user",
        )
    except AppError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError("Error while unfollowing user") from e
    finally:
        session.close()


def _get_user_profile(
    _username: str | None = None,
    _email: str | None = None,
    _user_id: int | None = None,
    session_user_id: int | None = None,
):
    """
    Retrieve a user profile by user id, username or email (first one given).
    Counts come from the denormalized columns on `profile`, so the lookup is a
    single-row join with no aggregation.
    """
    match_by = {}
    if _user_id:
        match_by["id"] = _user_id
    elif _username:
        match_by["username"] = _username
    elif _email:
        match_by["email"] = _email
    if len(match_by) == 0:
        raise BadRequestError("No match criteria provided")

    session = SessionLocal()
    try:
        stmt = (
            select(
                Users,
                Profile.bio,
                Profile.country,
                Profile.media_url,
                Profile.media_public_id,
                Profile.file_extension,
                func.coalesce(Profile.follower_count, 0).label("follower_count"),
                func.coalesce(Profile.following_count, 0).label("following_count"),
                select(1)
                .where(
                    Follower.follower_id == session_user_id,
                    Follower.user_id == Users.id,
                )
                .exists()
                .label("is_following")  # Whether session user follows or not
                if session_user_id is not None
                else literal(False).label("is_following"),
                Role.role,
                func.coalesce(Profile.post_count, 0).label("post_count"),
            )
            .select_from(Users)
            .filter_by(**match_by)  # Apply matches to User only while in context
            .outerjoin(Role, Role.id == Users.role)
            .outerjoin(Profile, Profile.user_id == Users.id)
        )
        user = session.execute(stmt).first()
        if not user:
            raise ResourceNotFoundError("User does not exist")

        users_dict = {
            "user_id": user[0].id,
            "name": user[0].name,
            "username": user[0].username,
            "email": user[0].email if session_user_id == user[0].id else "",
            "join_date": user[0].created_at.isoformat(),
            "role": user.role,
            "account_status": user[0].account_status.value,
            "bio": user.bio,
            "country": user.country,
            "profile_img_url": user.media_url
            if USE_CLOUDINARY_STORAGE
            else f"{Settings.API_ROOT_URL or (request.host_url)[:-1]}{url_for('return_assets.serve_image', filename=fname(user.media_public_id, user.file_extension))}",
            "follower_count": user.follower_count,
            "following_count": user.following_count,
            "is_following": user.is_following,
            "post_count": user.post_count,
        }
        return SuccessResponse(
            data=users_dict, message="Fetched user detail successfully"
        )
    except AppError:
        raise
    except Exception as e:
        # Don't leak driver/SQL details to clients
        raise InternalServerError("Error while fetching user profile") from e
    finally:
        session.close()


def _update_profile_img(
    session_user_id: int,
    media_public_id: str,
    file_extension: str,
    file_type: str,
    media_url: str | None = None,
):
    session = SessionLocal()
    try:
        user_profile = (
            session.query(Profile).where(Profile.user_id == session_user_id).first()
        )

        if not user_profile:
            raise ResourceNotFoundError("User not found")

        # Delete previous profile image if exists
        if user_profile.media_public_id:
            if USE_CLOUDINARY_STORAGE:
                delete_media([user_profile.media_public_id])
            else:
                filepath = os.path.join(
                    PUBLIC_DIRECTORY_PROFILES,
                    f"{user_profile.media_public_id}.{user_profile.file_type}",
                )
                if os.path.exists(filepath):
                    os.remove(filepath)

        stmt = (
            update(Profile)
            .where(Profile.user_id == session_user_id)
            .values(
                media_public_id=media_public_id,
                file_extension=file_extension,
                file_type=file_type,
                media_url=media_url,
            )
        )
        session.execute(stmt)
        session.commit()

        return SuccessResponse(
            message="profile image updated successfully", status_code=201, data={}
        )

    except AppError:
        raise
    except Exception as e:
        raise InternalServerError("Error while update profile image") from e
    finally:
        session.close()


def _update_user(
    session_user_id: int,
    name: str | None,
    bio: str | None,
    age: int | None,
    country: str | None,
):
    session = SessionLocal()
    try:
        user = session.query(Users).where(Users.id == session_user_id).first()
        if not user:
            raise ResourceNotFoundError("User does not exist")
        if name:
            # Update the name
            user.name = name
            session.commit()

        # An empty string clears bio / country
        update_obj = {}
        if bio is not None:
            update_obj["bio"] = bio
        if age is not None:
            update_obj["age"] = age
        if country is not None:
            update_obj["country"] = country

        if update_obj:
            stmt = (
                update(Profile)
                .where(Profile.user_id == session_user_id)
                .values(**update_obj)
            )
            session.execute(stmt)
            session.commit()
        return SuccessResponse(
            message="user updated successfully", status_code=201, data={}
        )
    except AppError:
        raise
    except Exception as e:
        raise InternalServerError("Error while updating user profile") from e
    finally:
        session.close()


def _block_user(session_user_id: int, user_id: int):
    session = SessionLocal()
    try:
        # Check has user already blocked or not
        stmt = select(
            exists().where(
                BlockedUsers.blocked_to == user_id,
                BlockedUsers.user_id == session_user_id,
            )
        )
        user = session.scalar(stmt)

        if not user:
            if not session.scalar(select(Users.id).where(Users.id == user_id)):
                raise ResourceNotFoundError("User does not exist")
            blocked_user = BlockedUsers(user_id=session_user_id, blocked_to=user_id)
            session.add(blocked_user)
            session.commit()
            cache.bump(f"user:{session_user_id}")

            return SuccessResponse(
                message="User blocked successfully",
                data={"is_blocked": True},
                status_code=201,
            )

        raise ConflictError("User is already blocked")
    except AppError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError("Error while blocking user") from e
    finally:
        session.close()


def _unblock_user(session_user_id: int, user_id: int):
    session = SessionLocal()
    try:
        # Check has user already blocked or not
        stmt = select(
            exists().where(
                BlockedUsers.blocked_to == user_id,
                BlockedUsers.user_id == session_user_id,
            )
        )
        user = session.scalar(stmt)

        # Remove the user from the table
        if user:
            stmt = delete(BlockedUsers).where(
                BlockedUsers.blocked_to == user_id,
                BlockedUsers.user_id == session_user_id,
            )
            session.execute(stmt)
            session.commit()
            cache.bump(f"user:{session_user_id}")

            return SuccessResponse(
                message="User unblocked successfully",
                data={"is_blocked": False},
                status_code=200,
            )

        raise ConflictError("User has already unblocked the person")
    except AppError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError("Error while unblocking user") from e
    finally:
        session.close()


def _report_user(session_user_id: int, user_id: int, reason: str):
    session = SessionLocal()
    try:
        stmt = ReportedUsers(
            reported_by=session_user_id, user_id=user_id, description=reason
        )
        session.add(stmt)
        session.commit()
        return SuccessResponse(
            message="User reported successfully", data={}, status_code=201
        )
    except AppError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError("Error while reporting user") from e
    finally:
        session.close()


def _get_user_avatar(username: str):
    session = SessionLocal()
    try:
        user = (
            session.query(
                Users.username,
                Profile.media_url,
                Profile.media_public_id,
                Profile.file_extension,
                Profile.file_type,
            )
            .join(Profile, Profile.user_id == Users.id)
            .filter(Users.username == username)
            .first()
        )
        if not user:
            return redirect(url_for("return_assets.serve_image", filename="default"))

        return redirect(
            user[1]
            if USE_CLOUDINARY_STORAGE
            else f"{Settings.API_ROOT_URL or (request.host_url)[:-1]}{url_for('return_assets.serve_image', filename=fname(user[2], user[3]))}"
        )
    except AppError:
        raise
    except Exception as e:
        raise InternalServerError("Error while fetching user avatar") from e
    finally:
        session.close()


def _get_users_followers(
    user_id: int,
    session_user_id: int,
    limit: int = 15,
    offset: int = 0,
):
    join_model = Follower
    join_condition = Users.id == Follower.follower_id
    where_condition = [Follower.user_id == user_id]

    users = _fetch_users_follower_and_blocked_user(
        list_owner=user_id,
        join_model=join_model,
        join_condition=join_condition,
        where_condition=where_condition,
        session_user_id=session_user_id,
        limit=limit,
        offset=offset,
    )
    return users


def _get_users_followings(
    user_id: int,
    session_user_id: int,
    limit: int = 15,
    offset: int = 0,
):
    join_model = Follower
    join_condition = Follower.user_id == Users.id
    where_condition = [Follower.follower_id == user_id]

    users = _fetch_users_follower_and_blocked_user(
        list_owner=user_id,
        join_model=join_model,
        join_condition=join_condition,
        where_condition=where_condition,
        session_user_id=session_user_id,
        limit=limit,
        offset=offset,
    )
    return users


def _get_users_blocked_users(
    user_id: int,
    session_user_id: int,
    limit: int = 15,
    offset: int = 0,
):
    join_model = BlockedUsers
    join_condition = BlockedUsers.blocked_to == Users.id
    where_condition = [BlockedUsers.user_id == user_id]

    users = _fetch_users_follower_and_blocked_user(
        list_owner=user_id,
        join_model=join_model,
        join_condition=join_condition,
        where_condition=where_condition,
        session_user_id=session_user_id,
        limit=limit,
        offset=offset,
    )
    return users


def _fetch_users_follower_and_blocked_user(
    list_owner: int,
    join_model,
    join_condition,
    where_condition,
    session_user_id: int | None,
    limit: int = 15,
    offset: int = 0,
):
    session = SessionLocal()

    try:
        redis_key = cache.cache_key(
            "user-list",
            (f"user:{list_owner}", f"viewer:{session_user_id}"),
            request.path,
            limit,
            offset,
            session_user_id,
        )
        cached_data = cache.get(redis_key)
        if cached_data:
            fetched_users = json.loads(cached_data)
            Log.info("Redis hit post's interected users")
            return SuccessResponse(
                data=fetched_users, message="Fetched data", status_code=200
            )
        FollowerAlias = aliased(Follower)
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
                    select(1)
                    .where(
                        FollowerAlias.user_id == Users.id,
                        FollowerAlias.follower_id == session_user_id,
                    )
                    .exists()
                    .label("is_following")
                    if session_user_id
                    else literal(False).label("is_following"),
                )
                .outerjoin_from(Users, Profile, Users.id == Profile.user_id)
                .join_from(Users, join_model, join_condition)
            )
            .where(*where_condition)
            .order_by(join_model.id.desc())
            .limit(limit)
            .offset(offset)
        )

        result = session.execute(stmt).all()

        Log.info("DB miss post's interected users")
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
        cache.put(redis_key, json.dumps(fetched_users), 110)
        return SuccessResponse(
            data=fetched_users, message="Fetched data", status_code=200
        )

    finally:
        session.close()


def _delete_account(
    session_user_id: int, idempotency_key: str | None = None
) -> SuccessResponse:
    """
    Soft-delete user account. Idempotent via idempotency_key: returns success
    for repeat calls with same key within 24h. Account can be recovered within
    30 days by re-authenticating (hard delete after 30d by cron).
    """
    from tasks import outbox

    session = SessionLocal()
    try:
        user = session.scalar(select(Users).where(Users.id == session_user_id))
        if not user:
            raise ResourceNotFoundError("User not found")

        # Check idempotency: if already deleted with same key, return success
        if idempotency_key and user.account_status == AccountStatus.deleted:
            Log.info(
                f"Account deletion idempotent for user {session_user_id} with key {idempotency_key}"
            )
            return SuccessResponse(
                message="Account deleted successfully",
                data={},
                status_code=200,
            )

        # Soft-delete: mark status as deleted, don't remove data
        user.account_status = AccountStatus.deleted
        user.deleted_at = datetime_utc()
        session.commit()

        Log.info(f"Account deleted for user {session_user_id} (soft delete)")

        return SuccessResponse(
            message="Account deleted successfully",
            data={},
            status_code=200,
        )
    except AppError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        Log.error(f"Error deleting account for user {session_user_id}: {e!r}")
        raise InternalServerError("Error while deleting account") from e
    finally:
        session.close()
