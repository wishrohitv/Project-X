from config import API_ENDPOINTS, ROLE
from middlewares import rate_limiter_middleware, verify_request_middleware
from models import AccountStatus
from modules import (
    Blueprint,
    json,
    make_response,
    request,
)
from repository.auth_repository import (
    _generate_otp_for_user,
    _login_user,
    _logout,
    _refresh_tokens,
    _request_password_reset,
    _reset_password,
    _signup_user,
    _verify_user,
)
from repository.user_repository import _get_user_profile
from utils import BadRequestError, LoggedUser, SuccessResponse, UnAuthorizedError

auth_blueprint = Blueprint("auth", __name__)
"""
url_prefix causing confilct
auth_blueprint = Blueprint(
    "auth",
    __name__,
    url_prefix = 'auth'
)
"""

route = API_ENDPOINTS()


# auth/signup
@auth_blueprint.route(route.auth_signup.route_name, methods=route.auth_signup.methods)
@rate_limiter_middleware(route.auth_signup, exponential=True)
def signup():
    body: dict = request.get_json()
    name: str | None = body.get("name")
    username: str | None = body.get("username")
    email: str | None = body.get("email")
    password1: str | None = body.get("password_1")
    password2: str | None = body.get("password_2")
    country: str | None = body.get("country") or "world"

    if not all([username, email, password1, password2]):
        raise BadRequestError("username, email and password are required")

    if password1 != password2:
        raise BadRequestError("Confirmation passwords did not match")

    return _signup_user(
        name=name,
        username=username,
        email=email,
        password=password1,
        role=ROLE.USER,  # Defualt role,
        account_status=AccountStatus.active,
        country=country,
    )


# /auth/login
@auth_blueprint.route(route.auth_login.route_name, methods=route.auth_login.methods)
@rate_limiter_middleware(route.auth_login, exponential=True)
def login():
    body: dict[str, str] = request.get_json()
    username = body.get("username")
    email = body.get("email")
    password = body.get("password")
    if not (username or email):
        raise BadRequestError("Username or email is required")
    if not password:
        raise BadRequestError("Password is required")

    return _login_user(username=username, email=email, password=password)


# /auth/logout
@auth_blueprint.route(route.auth_logout.route_name, methods=route.auth_logout.methods)
@rate_limiter_middleware(route.auth_logout, exponential=True)
@verify_request_middleware(route.auth_logout)
def logout(logged_user: LoggedUser, *args, **kwargs):
    # Get refresh token from logged_user
    refresh_token = logged_user.kwargs["refresh_token"]

    session_user_id = logged_user.user_id
    all_devices = str(request.args.get("all_device", False)).lower() == "true"
    _logout(refresh_token, session_user_id, all_devices)

    res = SuccessResponse({"message": "Logged out successfully"})
    res.delete_cookie(
        key="access-token",
    )
    res.delete_cookie(
        key="refresh-token",
    )
    return res


# /auth/refresh
@auth_blueprint.route(route.auth_refresh.route_name, methods=route.auth_refresh.methods)
@rate_limiter_middleware(route.auth_refresh, exponential=True)
def refresh_token():
    # for web, mobile
    refresh_token = request.cookies.get("refresh-token") or request.headers.get(
        "x-refresh-token", None
    )
    if not refresh_token:
        raise UnAuthorizedError("Refresh token is required")

    # verify refresh token
    return _refresh_tokens(refresh_token)


# /auth/otp/generate
@auth_blueprint.route(
    route.auth_generate_otp.route_name, methods=route.auth_generate_otp.methods
)
@rate_limiter_middleware(route.auth_generate_otp, exponential=True)
def generate_otp():
    body = request.get_json()
    user_id = body.get("user_id")
    username = body.get("username")

    if not (user_id or username):
        raise BadRequestError("user_id or username are required")
    return _generate_otp_for_user(user_id, username)


# auth/otp/verify
@auth_blueprint.route(
    route.auth_verify_otp.route_name,
    methods=route.auth_verify_otp.methods,
)
@rate_limiter_middleware(route.auth_verify_otp, exponential=True)
def verify():
    body = request.get_json()
    user_id = body.get("user_id")
    username = body.get("username")
    otp = body.get("otp")

    if not (user_id or username):
        raise BadRequestError("user_id or username are required")
    return _verify_user(user_id, username, otp)


# /auth/c/user sessionUser only
@auth_blueprint.route(
    route.auth_current_user.route_name, methods=route.auth_current_user.methods
)
@rate_limiter_middleware(route.auth_current_user, exponential=True)
@verify_request_middleware(route.auth_current_user)
def userSessionInfo(logged_user: LoggedUser, *args, **kwargs):
    user_id = logged_user.user_id
    return _get_user_profile(
        _user_id=user_id,
    )


# /auth/password/forgot
@auth_blueprint.route(
    route.auth_forgot_password.route_name,
    methods=route.auth_forgot_password.methods,
)
@rate_limiter_middleware(route.auth_forgot_password, exponential=True)
def forgot_password():
    body = request.get_json(silent=True) or {}
    username = body.get("username")
    email = body.get("email")

    if not (username or email):
        raise BadRequestError("Username or email is required")
    return _request_password_reset(username=username, email=email)


# /auth/password/reset
@auth_blueprint.route(
    route.auth_reset_password.route_name,
    methods=route.auth_reset_password.methods,
)
@rate_limiter_middleware(route.auth_reset_password, exponential=True)
def reset_password():
    body = request.get_json(silent=True) or {}
    username = body.get("username")
    email = body.get("email")
    otp = body.get("otp")
    password1 = body.get("password_1")
    password2 = body.get("password_2")

    if not (username or email):
        raise BadRequestError("Username or email is required")
    if not otp:
        raise BadRequestError("Reset code (otp) is required")
    if (
        not isinstance(password1, str)
        or not isinstance(password2, str)
        or not password1
    ):
        raise BadRequestError("password_1 and password_2 are required")
    if password1 != password2:
        raise BadRequestError("Confirmation passwords did not match")
    if len(password1) < 8:
        raise BadRequestError("Password must be at least 8 characters")

    return _reset_password(username=username, email=email, otp=otp, password=password1)
