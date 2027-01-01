"""
Named job handlers. Jobs travel through Redis as JSON, so producers refer to
a handler by name and pass JSON-serializable keyword arguments.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from settings import Settings


@dataclass(frozen=True)
class JobSpec:
    name: str
    func: Callable[..., Any]
    max_attempts: int


_REGISTRY: dict[str, JobSpec] = {}


def job(name: str, max_attempts: int | None = None):
    """Register `func` as the handler for job `name`."""

    def decorator(func):
        if name in _REGISTRY and _REGISTRY[name].func is not func:
            raise ValueError(f"Job {name!r} is already registered")
        _REGISTRY[name] = JobSpec(
            name=name,
            func=func,
            max_attempts=max_attempts or Settings.JOB_MAX_ATTEMPTS,
        )
        return func

    return decorator


def get_job(name: str) -> JobSpec | None:
    return _REGISTRY.get(name)


def registered_jobs() -> dict[str, JobSpec]:
    return dict(_REGISTRY)
