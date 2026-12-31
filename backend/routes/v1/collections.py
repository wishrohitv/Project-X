from config import API_ENDPOINTS
from middlewares import rate_limiter_middleware, verify_request_middleware
from modules import Blueprint, request
from repository.collection_repository import (
    _add_post_to_collection,
    _create_collection,
    _delete_collection,
    _get_collection_posts,
    _list_collections,
    _remove_post_to_collection,
    _update_collection,
)
from utils import BadRequestError, LoggedUser, SuccessResponse

collection_blueprint = Blueprint("collections", __name__)


route = API_ENDPOINTS()


# /collections/list/<int:user_id> GET
@collection_blueprint.route(
    route.collection_list.route_name, methods=route.collection_list.methods
)
@rate_limiter_middleware(route.collection_list, exponential=True)
@verify_request_middleware(route.collection_list)
def collection_list(logged_user: LoggedUser, *args, **kwargs):
    session_user_id = logged_user.user_id
    user_id = kwargs["user_id"]

    return _list_collections(user_id, session_user_id)


# /collections/<int:collection_id> GET
@collection_blueprint.route(
    route.collection.route_name, methods=route.collection.methods
)
@rate_limiter_middleware(route.collection, exponential=True)
@verify_request_middleware(route.collection)
def collection(logged_user: LoggedUser, *args, **kwargs):
    session_user_id = logged_user.user_id
    collection_id = kwargs["collection_id"]
    limit = request.args.get("limit", default=10, type=int)
    offset = request.args.get("offset", default=0, type=int)

    if limit < 1 or limit > 30 or offset < 0:
        raise BadRequestError(
            "limit must be between 1 and 30 and offset can't be negative"
        )

    return _get_collection_posts(collection_id, session_user_id, limit, offset)


# /collections/<int:collection_id> PATCH
@collection_blueprint.route(
    route.collection_update.route_name, methods=route.collection_update.methods
)
@rate_limiter_middleware(route.collection_update, exponential=True)
@verify_request_middleware(route.collection_update)
def update_collection(logged_user: LoggedUser, *args, **kwargs):
    session_user_id = logged_user.user_id
    collection_id = kwargs["collection_id"]
    body = request.get_json(silent=True) or {}
    name = body.get("name")
    description = body.get("description")

    return _update_collection(collection_id, session_user_id, name, description)


# /collections POST
@collection_blueprint.route(
    route.collection_create.route_name, methods=route.collection_create.methods
)
@rate_limiter_middleware(route.collection_create, exponential=True)
@verify_request_middleware(route.collection_create)
def create_collection(logged_user: LoggedUser, *args, **kwargs):
    session_user_id = logged_user.user_id
    body = request.get_json(silent=True) or {}
    name = body.get("name")
    description = body.get("description")
    if not name:
        raise BadRequestError("Collection name is required")

    return _create_collection(name, session_user_id, description)


# /collections/<int:collection_id>/<int:post_id> POST
@collection_blueprint.route(
    route.collection_add_post.route_name,
    methods=route.collection_add_post.methods,
)
@rate_limiter_middleware(route.collection_add_post, exponential=True)
@verify_request_middleware(route.collection_add_post)
def add_post(logged_user: LoggedUser, *args, **kwargs):
    session_user_id = logged_user.user_id
    collection_id = kwargs["collection_id"]
    post_id = kwargs["post_id"]

    _add_post_to_collection(collection_id, session_user_id, post_id)
    return SuccessResponse(
        data={}, message="Post added to collection successfully", status_code=201
    )


# /collections/<int:collection_id>/<int:post_id> DELETE
@collection_blueprint.route(
    f"{route.collection_remove_post.route_name}",
    methods=route.collection_remove_post.methods,
)
@rate_limiter_middleware(route.collection_remove_post, exponential=True)
@verify_request_middleware(route.collection_remove_post)
def remove_posts(logged_user: LoggedUser, *args, **kwargs):
    session_user_id = logged_user.user_id
    collection_id = kwargs["collection_id"]
    post_id = kwargs["post_id"]

    _remove_post_to_collection(collection_id, session_user_id, post_id)
    return SuccessResponse(
        data={},
        message="Post removed from collection successfully",
        status_code=200,
    )


# /collections/<int:collection_id> DELETE
@collection_blueprint.route(
    route.collection_delete.route_name,
    methods=route.collection_delete.methods,
)
@rate_limiter_middleware(route.collection_delete, exponential=True)
@verify_request_middleware(route.collection_delete)
def delete_collection(logged_user: LoggedUser, *args, **kwargs):
    session_user_id = logged_user.user_id
    collection_id = kwargs["collection_id"]

    _delete_collection(collection_id, session_user_id)
    return SuccessResponse(
        data={},
        message="Collection deleted successfully",
        status_code=200,
    )
