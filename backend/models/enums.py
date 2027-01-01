from modules import PyEnum


# Post's age ratings
class AgeRating(PyEnum.Enum):
    pg13 = "pg13"
    nsfw = "NSFW"


# Account's status
class AccountStatus(PyEnum.Enum):
    active = "active"
    suspended = "suspended"
    banned = "banned"
    deleted = "deleted"


# Notifications types
class NotificationType(PyEnum.Enum):
    mention = "mention"
    repost = "repost"
    quote = "quote"
    suggestion = "suggestion"  # Recommendation of post
    reply = "reply"
    warning = "warning"
    danger = "danger"
    systemUpdate = "system_update"
    follow = "follow"
    like = "like"


# OAuth providers
class Provider(PyEnum.Enum):
    local = "local"
    google = "google"
    x = "x"
    discord = "discord"
    apple = "apple"


# Reaction a user holds on a post. One row per (user, post) in the likes table.
class ReactionType(PyEnum.Enum):
    like = "like"
    dislike = "dislike"
