from repository import counter_repository
from services import counter_service

from tasks.queue import PermanentJobError
from tasks.registry import job


@job("counters.delta")
def apply_delta(event_id: str, deltas: list[list]) -> None:
    """Buffer an engagement event's counter deltas (exactly once per event_id)."""
    if not event_id or not isinstance(deltas, list):
        raise PermanentJobError("counters.delta needs event_id and deltas")
    for item in deltas:
        if (
            not isinstance(item, list)
            or len(item) != 4
            or not counter_repository.validate_delta(item[0], item[2])
        ):
            raise PermanentJobError(f"Invalid counter delta {item!r}")
    counter_service.record_deltas(event_id, deltas)


@job("counters.flush", max_attempts=1)
def flush() -> None:
    # Single attempt: the next periodic flush picks up whatever is left
    counter_service.flush()


@job("counters.reconcile", max_attempts=2)
def reconcile() -> None:
    counter_service.reconcile()
