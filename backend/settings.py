import os
from secrets import token_hex

from dotenv import load_dotenv

load_dotenv()


# Load environment variables from backend/.env and map them to Settings attributes.
# The values below are used throughout the backend and default properly when a variable is missing.
class Settings:
    PORT: int = int(os.environ.get("PORT", "5000"))
    HOST: str = os.environ.get("HOST", "0.0.0.0")
    DEBUG: bool = str(os.environ.get("DEBUG", "False")).lower() == "true"

    ORIGINS: str | None = os.environ.get("ORIGINS")
    APP_SECRET_KEY: str = os.environ.get("APP_SECRET_KEY", token_hex(64))
    DB_URL: str | None = os.environ.get("DATABASE_URL")

    GEMINI_API_KEY: str | None = os.environ.get("GEMINI_API_KEY")
    GEMINI_MODEL_NAME: str | None = os.environ.get("GEMINI_MODEL_NAME")
    REDIS_URL: str = os.environ.get("REDIS_URL", "redis://localhost:6379")
    RESEND_API_KEY: str | None = os.environ.get("RESEND_API_KEY")
    CLOUDINARY_URL: str | None = os.environ.get("CLOUDINARY_URL")

    API_ROOT_URL: str | None = os.environ.get("API_ROOT_URL")  # Domain name

    JWT_ACCESS_TOKEN_HASH_KEY: str = os.environ.get(
        "JWT_ACCESS_TOKEN_HASH_KEY", "Thisisdefaultkeyforhasing"
    )
    JWT_REFRESH_TOKEN_HASH_KEY: str = os.environ.get(
        "JWT_REFRESH_TOKEN_HASH_KEY", "Thisisdefaultkeyforhasingnotsameasaccess"
    )
    ACCESS_TOKEN_EXPIRY_MINUTES: int = int(
        os.environ.get("ACCESS_TOKEN_EXPIRY_MINUTES", "30")
    )  # Minute

    REFRESH_TOKEN_EXPIRY_MINUTES: int = int(
        os.environ.get("REFRESH_TOKEN_EXPIRY_MINUTES", str(60 * 24 * 10))
    )  # 10 days

    SECURE_COOKIE: bool = (
        str(os.environ.get("SECURE_COOKIE", "True")).lower() == "true"
    )  # Set always true

    HTTP_ONLY: bool = (
        str(os.environ.get("HTTP_ONLY", "True")).lower() == "true"
    )  # Set always true

    # Redis job queue and worker
    QUEUE_NAME: str = os.environ.get("QUEUE_NAME", "default")
    # Run worker threads inside the web process (dev default). In production
    # set it to false and run `python -m tasks.worker` as its own process.
    WORKER_IN_PROCESS: bool = (
        str(os.environ.get("WORKER_IN_PROCESS", "True")).lower() == "true"
    )
    JOB_MAX_ATTEMPTS: int = int(os.environ.get("JOB_MAX_ATTEMPTS", "5"))
    # Seconds between counter delta flushes to SQL
    COUNTER_FLUSH_INTERVAL: int = int(os.environ.get("COUNTER_FLUSH_INTERVAL", "2"))
    # Seconds between full counter reconciliation passes
    COUNTER_RECONCILE_INTERVAL: int = int(
        os.environ.get("COUNTER_RECONCILE_INTERVAL", "3600")
    )
    # Seconds between outbox relay passes (recovers events whose fast-path
    # publish after commit failed)
    OUTBOX_RELAY_INTERVAL: int = int(os.environ.get("OUTBOX_RELAY_INTERVAL", "5"))
    # Socket.IO message queue so a separate worker process can emit events.
    # Defaults to REDIS_URL when the worker runs out of process.
    SOCKETIO_MESSAGE_QUEUE: str | None = os.environ.get("SOCKETIO_MESSAGE_QUEUE")
    RATE_LIMIT_ENABLED: bool = (
        str(os.environ.get("RATE_LIMIT_ENABLED", "True")).lower() == "true"
    )
