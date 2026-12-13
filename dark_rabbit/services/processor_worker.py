import logging
import random
import time
from dataclasses import dataclass

from psycopg2 import errors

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

# The summary of processed events is logged at most this often (seconds), and
# only when events were processed
STATS_INTERVAL = 60


@dataclass
class ProcessingStats:
    """Totals of processed events, for the summary in the log"""

    events: int = 0
    failed: int = 0
    # Seconds spent in batches, commits included, and the part of it in handlers
    busy: float = 0.0
    handlers: float = 0.0
    slowest_id: int | None = None
    slowest: float = 0.0
    # Longest an event waited from being stored until its batch started (seconds)
    max_wait: float = 0.0

    @classmethod
    def of_events(cls, events) -> "ProcessingStats":
        """Stats of the processed ``events`` of one batch, without ``busy``"""
        slowest = max(events, key=lambda event: event.processing_time)
        # cr.now() is the start of the batch's transaction, on the database
        # clock that create_date was set with
        waited = events.env.cr.now() - min(events.mapped("create_date"))
        return cls(
            events=len(events),
            failed=len(events.filtered(lambda event: event.state == "failed")),
            handlers=sum(events.mapped("processing_time")),
            slowest_id=slowest.id,
            slowest=slowest.processing_time,
            max_wait=waited.total_seconds(),
        )

    def add(self, other: "ProcessingStats"):
        self.events += other.events
        self.failed += other.failed
        self.busy += other.busy
        self.handlers += other.handlers
        if other.slowest > self.slowest:
            self.slowest_id, self.slowest = other.slowest_id, other.slowest
        self.max_wait = max(self.max_wait, other.max_wait)


class DarkRabbitProcessorWorker(AbstractBackgroundServiceWorker):
    """Runs handlers of stored incoming events for a single database.

    Each cycle locks a batch of pending events of one ordering key, runs their
    handlers one by one, each in its own savepoint, and commits them together.
    Processors in other processes take other keys; when none is left, a cycle
    finds no events and pauses as an idle one does. A cycle that loses a key
    to another processor is followed at once.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._sleep_timeout: float = POLLING_INTERVAL
        # {event_id: concurrency errors so far} for events waiting for a retry
        self._concurrency_tries: dict[int, int] = {}
        # Events processed since the last summary, and when the first of their
        # batches started (time.monotonic())
        self._stats: ProcessingStats | None = None
        self._stats_started: float = 0.0

    def get_sleep_timeout(self):
        return self._sleep_timeout

    def run_service(self):
        # A cycle that raises, at any point up to the commit, keeps this pause
        self._sleep_timeout = POLLING_INTERVAL
        started = time.monotonic()
        with self.with_env() as env:
            try:
                events = env["dark.rabbit.event"]._lock_pending(BATCH_SIZE)
            except errors.SerializationFailure:
                # Another processor handled the key found after this
                # transaction started; a new transaction sees that: look
                # again at once
                events, sleep_timeout = env["dark.rabbit.event"], 0.0
            else:
                sleep_timeout = self._process_batch(events)
            # Read before the commit, which clears the cache
            processed = events.filtered(lambda event: event.state != "pending")
            batch = ProcessingStats.of_events(processed) if processed else None
        self._sleep_timeout = sleep_timeout
        if batch:
            # Counted once committed, with the time the commit took
            batch.busy = time.monotonic() - started
        self._update_stats(batch, started)

    def _update_stats(self, batch: ProcessingStats | None, started: float):
        """Add a committed batch to the stats, and log them every STATS_INTERVAL.

        Called on every cycle, idle ones included, so the end of a burst is
        logged at most STATS_INTERVAL after its first batch.
        """
        if batch:
            if self._stats is None:
                self._stats, self._stats_started = batch, started
            else:
                self._stats.add(batch)
        if self._stats is None:
            return
        elapsed = time.monotonic() - self._stats_started
        if elapsed < STATS_INTERVAL:
            return
        stats, self._stats = self._stats, None
        _logger.info(
            "Events processed: %s (%s failed) in %.0fs, busy %.1fs "
            "(handlers %.1fs): %.1f events/s. Slowest: event %s, %.3fs. "
            "Longest wait: %.1fs",
            stats.events,
            stats.failed,
            elapsed,
            stats.busy,
            stats.handlers,
            stats.events / stats.busy,
            stats.slowest_id,
            stats.slowest,
            stats.max_wait,
        )

    def _process_batch(self, events) -> float:
        """Run the handlers of a batch of locked pending events.

        :return: seconds to pause before the next batch
        """
        started = time.monotonic()
        for event in events:
            try:
                event._process()
            except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY as exc:
                return self._on_concurrency_error(event, exc)
            self._concurrency_tries.pop(event.id, None)
            if time.monotonic() - started >= BATCH_TIME_LIMIT:
                return 0
        # Other keys may have events left after a short batch: pause only when
        # none was found
        return 0 if events else POLLING_INTERVAL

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
