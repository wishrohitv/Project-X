from modules import Namespace, emit, join_room, jwt, request, rooms, logging
from settings import Settings
from utils import decode_jwt_token
from utils.extensions import socketio

Log = logging.getLogger(__name__)


class NotificationServer(Namespace):
    def __init__(self, namespace="/notifications"):
        super().__init__(namespace)

    # Default connect handler
    def on_auth_connect(self, auth: dict[str, str]):
        Log.info("Client connection attempt detected")

        access_token = auth.get("access_token")

        if not access_token:
            Log.warning("Connection rejected: No auth token provided")
            return False

        decoded_token = None

        try:
            decoded_token = decode_jwt_token(
                access_token, Settings.JWT_ACCESS_TOKEN_HASH_KEY
            )
        except jwt.ExpiredSignatureError:
            Log.warning("User token expired")
            return False
        except Exception as _:
            Log.warning("Invalid token structure")
            return False

        if decoded_token:
            user_id = decoded_token["payload"]["id"]
            # Emits target to=str(user_id); an int room never matched, so no
            # live notification was ever delivered
            join_room(str(user_id))
            emit("on_connect", {"success": True})
            Log.info(f"Client connected successfully. User ID: {user_id}")
        else:
            return False

    def on_disconnect(self):
        Log.info("Client disconnected")
        emit("on_disconnect", "Client disconnected")
