"""Importing this package registers every job handler."""

from . import counters, maintenance  # noqa: F401
from tasks.interface import bot_interface, notification_interface  # noqa: F401
