from database import redis_client
from modules import functools, request
from settings import Settings
from utils import RateLimitExceededError, RouteAccess


def rate_limiter_middleware(
    route: RouteAccess, limit: int = 5, period: int = 60, exponential: bool = False
):
    """
    Rate limiter middleware that limits the number of requests to a given endpoint.
    Defaults to 5 requests per 60 seconds.
    Args:
        route (RouteAccess): The endpoint to rate limit.
        limit (int): The maximum number of requests allowed within the period.
        period (int): The time period in seconds for the rate limit.
        exponential (bool): Whether to use exponential backoff for rate limiting.
    """

    def route_funtion(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            if not Settings.RATE_LIMIT_ENABLED:
                return func(*args, **kwargs)
            key = f"rate_limit_endpoint:{request.path}:{request.remote_addr}"
            # Create the key with its TTL atomically. INCR followed by EXPIRE
            # left a key without TTL (a permanent lockout) if the process died
            # in between.
            pipe = redis_client.pipeline(transaction=True)
            pipe.set(key, 0, ex=period, nx=True)
            pipe.incr(key)
            pipe.ttl(key)
            _, count, ttl = pipe.execute()
            if int(count) > limit:
                if exponential:
                    redis_client.expire(key, max(int(ttl), 0) + period)
                raise RateLimitExceededError(
                    f"Rate limit exceeded for endpoint {request.path if Settings.DEBUG else ''}, try after {redis_client.ttl(key)} seconds"
                )
            return func(*args, **kwargs)

        return wrapper

    return route_funtion
