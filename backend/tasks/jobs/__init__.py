"""Importing this package registers every job handler."""

from tasks.interface import bot_interface, notification_interface  # noqa: F401

from . import counters, maintenance  # noqa: F401
