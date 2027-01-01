from database import SessionLocal, redis_client
from models import Posts, Users
from modules import logging
from utils import get_usernames

from tasks.registry import job

log = logging.getLogger(__name__)

BOT_USER_ID = 1  # Seeded bot account (@Nara)


@job("bot.process_user_requests", max_attempts=2)
def process_user_requests(
    parent_post_id: int | None,
    current_post_id: int,
    replying_to: list[str] | None,  # List of username of the user who are in the thread
    text: str = "",
):
    if "nara" not in get_usernames(text):
        return

    # One bot answer per post. SET NX is atomic; the old EXISTS-then-SET let
    # two deliveries of the same job both call the model.
    key = f"rate_limit_agent:{current_post_id}"
    if not redis_client.set(key, 1, nx=True, ex=60):
        log.info(f"Rate limit exceeded for agent: {key}")
        return

    session = SessionLocal()
    try:
        current_post = (
            session.query(Posts, Users.username)
            .join(Users, Posts.user_id == Users.id)
            .filter(
                Posts.id == current_post_id,
                Posts.visibility,
                Posts.is_deleted.is_(False),
            )
            .first()
        )
    finally:
        session.close()

    if not current_post or current_post[0].user_id == BOT_USER_ID:
        return  # post gone, or the bot mentioning itself

    # Imported lazily: google-genai is slow to import and needs credentials
    from services.bot_service import gemini_agent

    try:
        result = gemini_agent(
            current_post[0].user_id, current_post[0].text, parent_post_id
        )
    except Exception:
        redis_client.delete(key)  # let the retry call the model again
        raise

    log.info(f"Agent call completed: result={result[:10] if result else None}")
    if not result:
        return

    from repository.post_repository import _create_post

    if replying_to is None:
        replying_to = [current_post[1]]
    else:
        replying_to = sorted(set(replying_to + [current_post[1]]))

    _create_post(
        user_id=BOT_USER_ID,
        text=result,
        tags=None,
        media_url=None,
        media_public_id=None,
        file_type=None,
        file_extension=None,
        age_rating="pg13",
        category=1,
        parent_post_id=current_post_id,
        is_reply=True,
        visibility=True,
        replying_to=replying_to,
    )
