from repository import counter_repository

from tasks import outbox
from tasks.registry import job


@job("outbox.relay", max_attempts=1)
def relay_outbox() -> None:
    # Single attempt: the relay runs again on the next interval anyway
    outbox.relay()


@job("maintenance.cleanup", max_attempts=3)
def cleanup() -> None:
    outbox.cleanup()
    counter_repository.delete_old_batches()
