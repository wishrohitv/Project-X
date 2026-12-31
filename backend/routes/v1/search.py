from config import API_ENDPOINTS
from middlewares import rate_limiter_middleware, verify_request_middleware
from modules import Blueprint, request
from repository.search_repository import (
    _posts_by_hashtag,
    _search_by_posts,
    _search_by_users,
    _search_prediction,
    _trending_hashtags,
    _trending_people,
)
from sqlalchemy.sql.functions import session_user
from utils import BadRequestError, LoggedUser, SuccessResponse

search_blueprint = Blueprint("search", __name__)

route = API_ENDPOINTS()


# /search GET
@search_blueprint.route(route.search.route_name, methods=route.search.methods)
@rate_limiter_middleware(route.search, limit=12)
@verify_request_middleware(route.search)
def search(logged_user: LoggedUser | None):
    session_user_id = logged_user.user_id if logged_user else None
    query = request.args.get("q")
    limit = request.args.get("limit", default=10, type=int)
    offset = request.args.get("offset", default=0, type=int)
    filter_by = request.args.get("filter_by", default="all")
    if not query or query.strip() == "":
        raise BadRequestError("No search query found")
    if filter_by not in ["people", "post", "all"]:
        raise BadRequestError("Invalid filter flag")
    if limit < 1 or limit > 10 or offset < 0:
        raise BadRequestError(
            "limit must be between 1 and 10 and offset can't be negative"
        )
    if filter_by == "people":
        return _search_by_users(query, session_user_id, limit, offset)
    if filter_by == "post":
        return _search_by_posts(
            query, limit=limit, offset=offset, session_user_id=session_user_id
        )
    return _search_prediction(query)


# /search/suggestion GET
@search_blueprint.route(
    route.search_suggestion.route_name, methods=route.search_suggestion.methods
)
@rate_limiter_middleware(route.search_suggestion, limit=12)
def search_predict():
    query = request.args.get("q")
    if not query or query.strip() == "":
        raise BadRequestError("No search query found")
    return _search_prediction(query)


# /trending GET
@search_blueprint.route(route.trending.route_name, methods=route.trending.methods)
@rate_limiter_middleware(route.trending, limit=12)
def trending():
    # TODO: Fetch trending hashtags(text prefix with #) by filtering post text
    """
    Trending hashtags
    Fetch trending hashtags by filtering post text
    """
    return _trending_hashtags()


# /trending/<string:hash_tag>/post GET
@search_blueprint.route(
    route.trending_posts.route_name, methods=route.trending_posts.methods
)
@rate_limiter_middleware(route.trending_posts, limit=12)
@verify_request_middleware(route.trending_posts)
def trending_posts(logged_user: LoggedUser | None, hash_tag: str):
    """
    Trending posts
    Fetch post by filtering post text
    Optional auth: logged in users get their real is_liked/is_bookmarked/is_reposted
    """
    session_user_id = logged_user.user_id if logged_user else None
    limit = request.args.get("limit", default=10, type=int)
    offset = request.args.get("offset", default=0, type=int)

    if limit < 1 or limit > 10 or offset < 0:
        raise BadRequestError(
            "limit must be between 1 and 10 and offset can't be negative"
        )

    return _posts_by_hashtag(
        hash_tag, limit=limit, offset=offset, session_user_id=session_user_id
    )


# /trending/people GET
@search_blueprint.route(
    route.trending_people.route_name, methods=route.trending_people.methods
)
@rate_limiter_middleware(route.trending_people, limit=12)
@verify_request_middleware(route.trending_people)
def trending_people(logged_user: LoggedUser | None):
    """
    Trending people
    People who got the most followers, replies, quotes, reposts and likes
    from others this week, then the most followed.
    Optional auth: logged in users get their real is_following and don't see
    themselves or blocked accounts
    """
    session_user_id = logged_user.user_id if logged_user else None
    limit = request.args.get("limit", default=5, type=int)

    if limit < 1 or limit > 20:
        raise BadRequestError("limit must be between 1 and 20")

    return _trending_people(session_user_id, limit=limit)
