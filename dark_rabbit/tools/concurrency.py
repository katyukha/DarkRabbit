import logging
import random
import time

from psycopg2 import errors

_logger = logging.getLogger(__name__)

#: Errors caused by concurrent transactions. The same work usually succeeds
#: when it is done again in a new transaction.
CONCURRENCY_ERRORS = (errors.SerializationFailure, errors.DeadlockDetected)

#: How many times to try before giving up
MAX_TRIES = 5

#: Random pause between tries (seconds). Random, so that two conflicting
#: processes do not retry at the same moment.
RETRY_DELAY = (0.1, 1.0)


def call_with_concurrency_retry(
    func, on_failure, tries=MAX_TRIES, delay=RETRY_DELAY, sleep=time.sleep
):
    """Call ``func``, retrying it on concurrency errors.

    ``func`` must open its own transaction: Odoo uses REPEATABLE READ, so a
    retry inside the same transaction sees the same snapshot and fails again.

    When all tries fail, ``on_failure(exc)`` is called with the last error
    and its result is returned. Any other error is raised at once.
    """
    for attempt in range(1, tries + 1):
        try:
            return func()
        except CONCURRENCY_ERRORS as exc:
            if attempt >= tries:
                _logger.error(
                    "Concurrency error is still there after %s tries, giving up",
                    tries,
                    exc_info=True,
                )
                return on_failure(exc)
            wait = random.uniform(*delay)
            _logger.info(
                "Concurrency error (%s), try %s of %s failed, retrying in %.2fs",
                type(exc).__name__,
                attempt,
                tries,
                wait,
            )
            sleep(wait)
