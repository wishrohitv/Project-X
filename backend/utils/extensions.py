from modules import SocketIO
from settings import Settings

_origins = Settings.ORIGINS.split(",") if Settings.ORIGINS else "*"

# A worker running in its own process emits through the Redis message queue;
# the web process relays those events to connected clients. In-process
# workers don't need it.
# SOCKETIO_MESSAGE_QUEUE: unset -> automatic, "none" -> disabled, URL -> that URL
_configured = Settings.SOCKETIO_MESSAGE_QUEUE
if _configured is None or _configured == "":
    _message_queue = None if Settings.WORKER_IN_PROCESS else Settings.REDIS_URL
elif _configured.lower() == "none":
    _message_queue = None
else:
    _message_queue = _configured

socketio = SocketIO(
    cors_allowed_origins=_origins,
    **({"message_queue": _message_queue} if _message_queue else {}),
)
