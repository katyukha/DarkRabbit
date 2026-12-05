import logging
import random
import time
from collections.abc import Callable
from typing import TypeVar

from odoo.service.model import PG_CONCURRENCY_EXCEPTIONS_TO_RETRY

_logger = logging.getLogger(__name__)

T = TypeVar("T")

#: How many times to try before giving up
MAX_TRIES = 5

#: Random pause between tries (seconds). Random, so that two conflicting
#: processes do not retry at the same moment.
RETRY_DELAY = (0.1, 1.0)


def call_with_concurrency_retry(
    func: Callable[[], T],
    on_failure: Callable[[Exception], T],
    tries: int = MAX_TRIES,
    delay: tuple[float, float] = RETRY_DELAY,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """Call ``func``, retrying it on concurrency errors.

    ``func`` must open its own transaction: Odoo uses REPEATABLE READ, so a
    retry inside the same transaction sees the same snapshot and fails again.

    When all tries fail, ``on_failure(exc)`` is called with the last error
    and its result is returned. Any other error is raised at once.
    ``func`` is called at least once, even if ``tries`` is less than 1.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            return func()
        except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY as exc:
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
