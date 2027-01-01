from flask import request

from .app_errors import BadRequestError


def read_pagination(default_limit: int = 10, max_limit: int = 30) -> tuple[int, int]:
    """Read ?limit=&offset= and reject values that would fail or overload SQL."""
    limit = request.args.get("limit", type=int, default=default_limit)
    offset = request.args.get("offset", type=int, default=0)
    if limit is None or limit < 1 or limit > max_limit:
        raise BadRequestError(f"limit must be between 1 and {max_limit}")
    if offset is None or offset < 0:
        raise BadRequestError("offset can't be negative")
    return limit, offset
