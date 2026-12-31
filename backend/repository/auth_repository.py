from database import SessionLocal, redis_client
from models import (
    AccountStatus,
    Profile,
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
    jwt,
    or_,
    os,
    request,
    select,
    update,
)
from services.cloudinary_service import delete_media
from services.mail_service import send_otp, send_password_reset_otp
from settings import Settings
from utils import (
    AccessRefreshTokens,
    AppError,
    BadRequestError,
    ForbiddenError,
    InternalServerError,
    InvalidCredentialsError,
    RateLimitExceededError,
    ResourceNotFoundError,
    SuccessResponse,
    TokenExpiredError,
    decode_jwt_token,
    generate_jwt_token,
    generate_otp,
    match_password,
    return_hashed_bytes,
)


def _generate_access_and_refresh_token(user: Users, message: str) -> SuccessResponse:

    client_type = request.headers.get("x-client-type")
    if not client_type or client_type not in ["web", "mobile"]:
        raise InvalidCredentialsError("Invalid client type")
    session = SessionLocal()
    access_obj = {
        "id": user.id,
        "name": user.name,
        "username": user.username,
        "email": user.email,
        "join_date": user.created_at.strftime("%Y-%m-%d %H:%M:%S"),
        "role": user.role,
        "account_status": user.account_status.value,
    }
    refresh_obj = {
        "id": user.id,
        "name": user.name,
        "username": user.username,
    }

    access_token = generate_jwt_token(
        user_data=access_obj,
        hash_key=Settings.JWT_ACCESS_TOKEN_HASH_KEY,
        expire_in_minute=Settings.ACCESS_TOKEN_EXPIRY_MINUTES,
    )
    refresh_token = generate_jwt_token(
        user_data=refresh_obj,
        hash_key=Settings.JWT_REFRESH_TOKEN_HASH_KEY,
        expire_in_minute=Settings.REFRESH_TOKEN_EXPIRY_MINUTES,
    )
    try:
        stmt = Sessions(user_id=user.id, refresh_token=refresh_token)
        session.add(stmt)
        session.commit()
    except Exception as e:
        session.rollback()
        raise InternalServerError(str(e)) from e
    finally:
        # Close the session
        session.close()

    payload = {"user_id": user.id, "username": user.username}
    if client_type == "mobile":
        payload["access_token"] = access_token
        payload["refresh_token"] = refresh_token
    res = SuccessResponse(
        data=payload,
        status_code=200,
        message=message,
    )
    if client_type == "web":
        res.set_cookie(
            key="access-token",
            value=access_token,
            httponly=Settings.HTTP_ONLY,
            secure=Settings.SECURE_COOKIE,
            path="/",
            samesite="None",
            max_age=Settings.ACCESS_TOKEN_EXPIRY_MINUTES * 60,
        )
        res.set_cookie(
            key="refresh-token",
            value=refresh_token,
            httponly=Settings.HTTP_ONLY,
            secure=Settings.SECURE_COOKIE,
            path="/",
            samesite="None",
            max_age=Settings.REFRESH_TOKEN_EXPIRY_MINUTES * 60,
        )
    return res


def _signup_user(
    name: str,
    username: str,
    email: str,
    password: str,
    role: int,
    account_status: AccountStatus,
    country: str,
):
    session = SessionLocal()
    try:
        # Check if user already exist
        user = (
            session.query(Users)
            .filter(or_(Users.username == username, Users.email == email))
            .first()
        )
        if user:
            raise BadRequestError("User already exists")
        # Add a user
        new_user = Users(
            name=name,
            username=username,
            email=email,
            password=return_hashed_bytes(password.encode("ascii")),
            role=role,
            account_status=account_status,
            profile=Profile(country=country),
        )
        session.add(new_user)
        session.commit()
        session.refresh(new_user)
        user_obj = {
            "id": new_user.id,
            "name": new_user.name,
            "username": new_user.username,
            "email": new_user.email,
            "join_date": new_user.created_at.isoformat(),
            "role": new_user.role,
            "account_status": new_user.account_status.value,
        }

        return SuccessResponse(
            data=user_obj, status_code=201, message="User created successfully"
        )
    except AppError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError("Error while creating user") from e
    finally:
        # Close the session
        session.close()


def _generate_otp_for_user(user_id: int | None = None, username: str | None = None):
    session = SessionLocal()
    # TODO: check email bounce

    redis_key = f"rate_limit_otp:{user_id or username}"
    total_otp_generated_key = f"rate_limit_otp:{request.remote_addr}"

    total_otp_generated_count = redis_client.incr(total_otp_generated_key)
    if total_otp_generated_count > 6:
        if redis_client.ttl(total_otp_generated_key) < 0:
            redis_client.expire(total_otp_generated_key, 60 * 60 * 24)
        raise RateLimitExceededError("Rate limit exceeded. Try again after 24 hour")

    count = redis_client.incr(redis_key)

    if count == 1:
        redis_client.expire(redis_key, 30)

    if count > 3:
        ttl = redis_client.ttl(redis_key)
        raise RateLimitExceededError(
            f"Rate limit exceeded. Try again after {ttl} seconds."
        )

    try:
        user = (
            session.query(Users)
            .filter(or_(Users.id == user_id, Users.username == username))
            .first()
        )
        if not user:
            raise ResourceNotFoundError("User not found")
        if user.is_verified:
            raise BadRequestError("User already verified")
        otp = generate_otp()
        # Key by the account's id, not the request field: a request with only
        # a username used to store every code under "otp:None".
        redis_client.set(f"otp:{user.id}", otp, ex=600)
        send_otp(user.email, str(otp))
        session.close()
        return SuccessResponse(
            data={"message": "OTP generated successfully"}, status_code=200
        )
    except AppError:
        raise
    except Exception as e:
        raise InternalServerError("Failed to generate OTP") from e


def _verify_user(user_id: int | None, username: str | None, entered_otp: str):
    session = SessionLocal()

    try:
        user = (
            session.query(Users)
            .filter(or_(Users.id == user_id, Users.username == username))
            .first()
        )
        if not user:
            raise ResourceNotFoundError("User not found")
        if user.is_verified:
            raise BadRequestError("User already verified")

        otp_key = f"otp:{user.id}"
        stored_otp = redis_client.get(otp_key)

        if not stored_otp:
            raise BadRequestError("OTP expired")
        if stored_otp != str(entered_otp):
            raise BadRequestError("Invalid OTP")

        user.is_verified = True
        session.commit()
        redis_client.delete(otp_key)  # A code works only once.
        return SuccessResponse(
            data={"message": "OTP verified successfully"}, status_code=200
        )
    except AppError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError("Failed to verify OTP") from e
    finally:
        session.close()


def _login_user(username, email, password):
    """
    Check user's account status ["active", "suspended", "banned", "deleted"]
    """
    session = SessionLocal()
    # Query the user
    users = (
        session.query(Users)
        .where(or_(Users.email == email, Users.username == username))
        .first()
    )
    session.close()
    if not users:
        raise ResourceNotFoundError("User not found")
    if users.account_status == AccountStatus.suspended:
        raise ForbiddenError("User is suspended")
    if users.account_status == AccountStatus.banned:
        raise ForbiddenError("User is banned")
    if users.account_status == AccountStatus.deleted:
        raise ForbiddenError("User is deleted")
    if not match_password(password.encode("ascii"), users.password):
        raise ForbiddenError("Invalid password")

    res = _generate_access_and_refresh_token(users, "Logged in successfully")

    return res


def _refresh_tokens(refresh_token: str):
    session = SessionLocal()
    try:
        decoded_data = decode_jwt_token(
            refresh_token, Settings.JWT_REFRESH_TOKEN_HASH_KEY
        )
        if not decoded_data:
            raise TokenExpiredError("Token expired, Please login again")
        user_id = decoded_data["payload"]["id"]

        stmt = (
            select(Users, Sessions.refresh_token)
            .join_from(Users, Sessions)
            .where(Sessions.refresh_token == refresh_token)
        )
        user_result = session.execute(stmt).first()

        if not user_result or refresh_token != user_result[1]:
            raise TokenExpiredError("Invalid refresh token")
        # Delete previous refresh token of user
        stmt = (
            update(Sessions)
            .where(Sessions.refresh_token == refresh_token, Sessions.user_id == user_id)
            .values(refresh_token="")
        )
        session.execute(stmt)
        session.commit()

        user: Users = user_result[0]

        res = _generate_access_and_refresh_token(user, "Session successfully refreshed")

        return res
    except AppError:
        session.rollback()
        raise
    except jwt.InvalidSignatureError:
        raise TokenExpiredError("Invalid refresh token")
    except jwt.ExpiredSignatureError:
        raise TokenExpiredError("Refresh token expired")
    except Exception as e:
        session.rollback()
        raise InternalServerError("Error while refreshing session") from e
    finally:
        session.close()


def _logout(refresh_token: str, user_id: int, all_devices=False):
    session = SessionLocal()
    try:
        user = None
        if all_devices:
            user = session.query(Sessions).filter_by(user_id=user_id).first()
        else:
            user = (
                session.query(Sessions).filter_by(refresh_token=refresh_token).first()
            )
        if not user:
            raise ResourceNotFoundError("User session not found")

        # This will help to obtain analytics on active devices
        if all_devices:
            stmt = (
                update(Sessions)
                .where(Sessions.user_id == user_id)
                .values(refresh_token=None)
            )
            session.execute(stmt)
            session.commit()

        else:
            stmt = (
                update(Sessions)
                .where(Sessions.refresh_token == refresh_token)
                .values(refresh_token=None)
            )
            session.execute(stmt)
            session.commit()

    except AppError:
        raise

    except Exception as e:
        raise InternalServerError("Failed to logout") from e

    finally:
        # Close the session
        session.close()


def _request_password_reset(username: str | None, email: str | None):
    """
    Email a 6 digit password reset code to the account matching username or email
    """
    # Count every request from this IP (unknown accounts too) before the lookup
    ip_key = f"rate_limit_reset_ip:{request.remote_addr}"
    ip_count = redis_client.incr(ip_key)
    if ip_count == 1 or redis_client.ttl(ip_key) < 0:
        redis_client.expire(ip_key, 60 * 60 * 24)
    if ip_count > 6:
        raise RateLimitExceededError("Rate limit exceeded. Try again after 24 hour")

    session = SessionLocal()
    try:
        user = (
            session.query(Users)
            .where(or_(Users.email == email, Users.username == username))
            .first()
        )
        if not user:
            raise ResourceNotFoundError("User not found")
        if user.account_status == AccountStatus.suspended:
            raise ForbiddenError("User is suspended")
        if user.account_status == AccountStatus.banned:
            raise ForbiddenError("User is banned")
        if user.account_status == AccountStatus.deleted:
            raise ForbiddenError("User is deleted")

        user_key = f"rate_limit_reset:{user.id}"
        count = redis_client.incr(user_key)
        if count == 1:
            redis_client.expire(user_key, 30)
        if count > 3:
            ttl = redis_client.ttl(user_key)
            raise RateLimitExceededError(
                f"Rate limit exceeded. Try again after {ttl} seconds."
            )

        otp = generate_otp()
        redis_client.set(f"password_reset_otp:{user.id}", otp, ex=600)
        send_password_reset_otp(user.email, str(otp))
        return SuccessResponse(
            data={"user_id": user.id},
            status_code=200,
            message="Password reset code sent",
        )
    except AppError:
        raise
    except Exception as e:
        raise InternalServerError("Failed to send password reset code") from e
    finally:
        session.close()


def _reset_password(
    username: str | None,
    email: str | None,
    otp: str | int,
    password: str,
):
    """
    Set a new password using the emailed reset code, then revoke all sessions
    """
    session = SessionLocal()
    try:
        user = (
            session.query(Users)
            .where(or_(Users.email == email, Users.username == username))
            .first()
        )
        if not user:
            raise ResourceNotFoundError("User not found")

        otp_key = f"password_reset_otp:{user.id}"
        stored_otp = redis_client.get(otp_key)
        if not stored_otp:
            raise BadRequestError("Reset code expired")
        if stored_otp != str(otp).strip():
            raise BadRequestError("Invalid reset code")

        try:
            user.password = return_hashed_bytes(password.encode("ascii"))
        except UnicodeEncodeError:
            raise BadRequestError("Password must contain only ASCII characters")

        # The reset code was sent to the account email, so the email is verified
        if not user.is_verified:
            user.is_verified = True

        # Revoke every refresh token so all devices must log in again
        session.execute(
            update(Sessions)
            .where(Sessions.user_id == user.id)
            .values(refresh_token=None)
        )
        session.commit()
        redis_client.delete(otp_key)

        return SuccessResponse(
            data={}, status_code=200, message="Password updated successfully"
        )
    except AppError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError("Failed to reset password") from e
    finally:
        session.close()
