from typing import Any
from uuid import uuid4

from modules import datetime, jwt, timedelta
from settings import Settings


def decode_jwt_token(client_token, hash_key):
    """
    Decodes a JWT token using the application's hash key.
    exception should be handled by the caller.
    Args:
        client_token (str): The JWT token to decode.
        hash_key (str): The hash key to use for decoding.

    Returns:
        dict: The decoded token payload.
    """
    data = jwt.decode(jwt=client_token, key=hash_key, algorithms="HS256")
    return data


def generate_jwt_token(user_data: dict[str, Any], hash_key: str, expire_in_minute: int):
    current_time = datetime.now() + timedelta(minutes=expire_in_minute)
    unix_timestamp = current_time.timestamp()  # expiry time

    # jti makes every token unique. Without it two tokens issued in the same
    # second were identical, so refresh-token rotation handed back the token
    # it had just revoked.
    payload = {"payload": user_data, "exp": int(unix_timestamp), "jti": uuid4().hex}

    token = jwt.encode(payload, hash_key, algorithm="HS256")
    return token
