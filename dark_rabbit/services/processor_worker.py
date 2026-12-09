import logging
import random
import time

from odoo.service.model import PG_CONCURRENCY_EXCEPTIONS_TO_RETRY

from odoo.addons.generic_background_service import AbstractBackgroundServiceWorker

_logger = logging.getLogger(__name__)

# Most events in one batch; a batch is one transaction
BATCH_SIZE = 50

# A batch stops after the event that takes it past this time (seconds), so that
# slow handlers cannot keep its transaction, locks and snapshot for long
BATCH_TIME_LIMIT = 5

# Pause before looking for new events when none were left (seconds)
POLLING_INTERVAL = 0.3

# Tries for an event whose handler hits concurrency errors; after the last one
# the event is marked failed
MAX_TRIES = 5

# Random pause before the next try of such an event (seconds). Random, so that
# two conflicting processes do not retry at the same moment.
RETRY_DELAY = (0.1, 1.0)


class DarkRabbitProcessorWorker(AbstractBackgroundServiceWorker):
    """Runs handlers of stored incoming events for a single database.

    Each cycle locks a batch of pending events, runs their handlers one by one,
    each in its own savepoint, and commits them together.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._sleep_timeout: float = POLLING_INTERVAL
        # {event_id: concurrency errors so far} for events waiting for a retry
        self._concurrency_tries: dict[int, int] = {}

    def get_sleep_timeout(self):
        return self._sleep_timeout

    def run_service(self):
        # A cycle that raises, at any point up to the commit, keeps this pause
        self._sleep_timeout = POLLING_INTERVAL
        with self.with_env() as env:
            sleep_timeout = self._process_batch(env)
        self._sleep_timeout = sleep_timeout

    def _process_batch(self, env) -> float:
        """Run the handlers of one batch of pending events.

        :return: seconds to pause before the next batch
        """
        started = time.monotonic()
        events = env["dark.rabbit.event"]._lock_pending(BATCH_SIZE)
        for event in events:
            try:
                event._process()
            except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY as exc:
                return self._on_concurrency_error(event, exc)
            self._concurrency_tries.pop(event.id, None)
            if time.monotonic() - started >= BATCH_TIME_LIMIT:
                return 0
        return 0 if len(events) == BATCH_SIZE else POLLING_INTERVAL

    def _on_concurrency_error(self, event, exc: Exception) -> float:
        """End the batch at an event whose handler hit a concurrency error.

        The handler's savepoint is rolled back, so the events before it are
        committed with the batch. A retry in this transaction would see the
        same snapshot and fail again, so the event is retried as the first one
        of the next batch, until MAX_TRIES.

        :return: seconds to pause before the next batch
        """
        tries = self._concurrency_tries.pop(event.id, 0) + 1
        if tries < MAX_TRIES:
            self._concurrency_tries[event.id] = tries
            wait = random.uniform(*RETRY_DELAY)
            _logger.info(
                "Concurrency error (%s) on event %s, try %s of %s failed, "
                "retrying in %.2fs",
                type(exc).__name__,
                event.id,
                tries,
                MAX_TRIES,
                wait,
            )
            return wait

        _logger.error(
            "Concurrency error on event %s is still there after %s tries, giving up",
            event.id,
            tries,
            exc_info=exc,
        )
        event.env["dark.rabbit.event"]._handle_message__mark_error(event, exc)
        return 0
