import logging
import time

import psycopg2

from odoo.addons.generic_background_service import AbstractBackgroundServiceWorker

from ..tools.concurrency import call_with_concurrency_retry
from ..tools.dark_connection_pool import DarkConnectionPool
from ..tools.dark_consumer import DarkRabbitConsumer, DarkRabbitMessage

_logger = logging.getLogger(__name__)

# Every RELOAD_PERIOD seconds, worker will check that database for
# configuration changes, and reload or drop consumers if configuration changes.
RELOAD_PERIOD = 2  # seconds

# POLLING_CYCLE_INTERVAL represents the timeout between event polling cycles
POLLING_CYCLE_INTERVAL = 0.3  # seconds


class DarkRabbitConsumerWorker(AbstractBackgroundServiceWorker):
    """This class represents service worker for single database.

    This worker contains pool of rabbit consumers (each represent separate connection),
    and polls these consumers for events in the loop,
    attempting to read predefined amount of events.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Consumer registry
        # Dict: {conn_id: DarkRabbitConsumer}
        self._consumer_registry = DarkConnectionPool(
            connection_factory=lambda config: DarkRabbitConsumer(
                consumer_config=config,
                callback_on_message=self._on_message,
            )
        )

        self._reload_timestamp = None

        # Set when the current polling cycle handled at least one message
        self._got_message = False

    def get_sleep_timeout(self):
        # No pause while messages flow; pause when idle to avoid a busy loop
        return 0 if self._got_message else POLLING_CYCLE_INTERVAL

    # missing-return targets Odoo overrides; the base method returns None
    def on_error(self, exc: Exception) -> None:  # pylint: disable=missing-return
        # A cycle that raised after handling a message must still pause
        # before the next one, or a persistent error repeats with no wait.
        self._got_message = False
        super().on_error(exc)

    def on_init(self):
        # We have to reload consumers on init
        self.reload_consumers()

    def _get_consumer_config(self):
        with self.with_env() as env:
            connections_map = {
                c.id: c.get_consumer_config()
                for c in env["dark.rabbit.connection"].search(
                    [
                        ("queue_ids.listen", "=", True),
                    ]
                )
            }
        return connections_map

    def reload_consumers(self):
        try:
            connections_map = self._get_consumer_config()
        except psycopg2.OperationalError:
            _logger.warning(
                "Cannot obtain consumer configuration. Possibly postgresql is not accessible. "
                "Shutting down all consumers."
            )
            connections_map = {}

        self._consumer_registry.update_config(connections_map)
        self._reload_timestamp = time.time()

    def on_shutdown(self):
        self._consumer_registry.close_all()

    def _on_message(self, message: DarkRabbitMessage):
        self._got_message = True

        # Each try runs in its own transaction (see call_with_concurrency_retry).
        # The next message is taken only after this one is stored; the
        # processor service runs its handler.
        def store():
            with self.with_env() as env:
                env["dark.rabbit.event"].store_message(message)

        def save_failed(exc: Exception):
            with self.with_env() as env:
                env["dark.rabbit.event"].handle_message_failed(message, exc)

        try:
            call_with_concurrency_retry(store, save_failed)
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            # Database unreachable or connection lost: the consumer requeues
            # the message, and it is stored once the database is back.
            raise
        except Exception as exc:
            # A message that cannot be stored as it is (for example a body
            # that is not valid UTF-8) would come back on every redelivery and
            # block the queue. Store it as a failed event instead; if that
            # fails too, the error reaches the consumer, which requeues it.
            _logger.error("Cannot store message %s", message, exc_info=True)
            save_failed(exc)

    def run_service(self):
        self._got_message = False

        # Reload consumers if needed
        if (
            self._reload_timestamp
            and time.time() - self._reload_timestamp > RELOAD_PERIOD
        ):
            self.reload_consumers()

        self._consumer_registry.process_data_events()
