import contextlib
from types import SimpleNamespace
from unittest.mock import patch

import psycopg2

from odoo.tests.common import TransactionCase
from odoo.tools import mute_logger

from odoo.addons.dark_rabbit.services.consumer_worker import DarkRabbitConsumerWorker
from odoo.addons.dark_rabbit.tools.dark_consumer import DarkRabbitMessage

EVENT_LOGGER = "odoo.addons.dark_rabbit.models.event"
SQL_LOGGER = "odoo.sql_db"


class TestUnstorableMessage(TransactionCase):
    """A message the consumer cannot store as it is must not block the queue."""

    def setUp(self):
        super().setUp()
        self.Event = self.env["dark.rabbit.event"]
        handler_model = self.env["test.dark.rabbit.handler"]
        self.handler = self.env["dark.rabbit.handler"].search(
            [
                ("model_id.model", "=", handler_model._name),
                ("method_name", "=", "_on_dark_rabbit_event"),
            ]
        )
        self.assertEqual(len(self.handler), 1)
        self.connection = self.env["dark.rabbit.connection"].create(
            {"name": "Unstorable test", "code": "unstorable-test", "host": "localhost"}
        )
        self.queue = self.env["dark.rabbit.queue"].create(
            {"connection_id": self.connection.id, "queue_name": "unstorable.test"}
        )

        # Built without the background-service __init__: no threads, no broker.
        # The worker's transactions run inside the test's own.
        self.worker = object.__new__(DarkRabbitConsumerWorker)
        self.worker.with_env = lambda: contextlib.nullcontext(self.env)

        # These messages are stored as failed events: the handler never runs
        patcher = patch.object(
            type(handler_model),
            "_on_dark_rabbit_event",
            side_effect=AssertionError("handler must not be called"),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _message(self, body):
        return DarkRabbitMessage(
            channel=None,
            method=SimpleNamespace(routing_key="unstorable.test", delivery_tag=1),
            properties=SimpleNamespace(
                correlation_id=None,
                app_id=None,
                message_id="unstorable-test-message",
                type=None,
                timestamp=None,
                content_type="application/json",
            ),
            body=body,
            connection_id=self.connection.id,
            queue_id=self.queue.id,
            handler_id=self.handler.id,
        )

    def _events(self):
        return self.Event.search([("queue_id", "=", self.queue.id)])

    @mute_logger(EVENT_LOGGER)
    def test_invalid_utf8_is_stored_as_failed(self):
        self.worker._on_messages([self._message(b'{"name": "caf\xe9"}')])
        event = self._events()
        self.assertEqual(len(event), 1)
        self.assertEqual(event.state, "failed")
        # Kept for a manual retry
        self.assertEqual(event.handler_id, self.handler)
        self.assertIn("UnicodeDecodeError", event.error_msg)
        self.assertEqual(event.body, '{"name": "caf\\xe9"}')

    @mute_logger(EVENT_LOGGER, SQL_LOGGER)
    def test_nul_character_is_stored_as_failed(self):
        self.worker._on_messages([self._message(b'{"name": "a\x00b"}')])
        event = self._events()
        self.assertEqual(len(event), 1)
        self.assertEqual(event.state, "failed")
        self.assertEqual(event.body, '{"name": "a\\x00b"}')

    def test_batch_is_stored_in_order(self):
        bodies = ['{"name": "1"}', '{"name": "2"}', '{"name": "3"}']
        with patch.object(type(self.Event), "store_message") as store_one:
            self.worker._on_messages([self._message(b.encode()) for b in bodies])
        store_one.assert_not_called()
        events = self._events().sorted("id")
        self.assertEqual(events.mapped("body"), bodies)
        self.assertEqual(set(events.mapped("state")), {"pending"})

    @mute_logger(EVENT_LOGGER, SQL_LOGGER)
    def test_bad_message_does_not_affect_its_batch(self):
        self.worker._on_messages(
            [
                self._message(b'{"name": "1"}'),
                self._message(b'{"name": "a\x00b"}'),
                self._message(b'{"name": "3"}'),
            ]
        )
        events = self._events().sorted("id")
        self.assertEqual(events.mapped("state"), ["pending", "failed", "pending"])
        self.assertEqual(
            events.mapped("body"),
            ['{"name": "1"}', '{"name": "a\\x00b"}', '{"name": "3"}'],
        )

    def test_connection_error_is_raised_for_requeue(self):
        with (
            patch.object(
                type(self.Event),
                "create",
                # A second call would store the message alone instead of raising
                side_effect=[
                    psycopg2.OperationalError("server closed the connection"),
                    self.Event,
                ],
            ),
            self.assertRaises(psycopg2.OperationalError),
        ):
            self.worker._on_messages([self._message(b'{"name": "ok"}')])
        self.assertFalse(self._events())

    @mute_logger(EVENT_LOGGER)
    def test_error_is_raised_when_failed_event_cannot_be_stored(self):
        with (
            patch.object(
                type(self.Event),
                "create",
                side_effect=[
                    ValueError("store batch"),
                    ValueError("store"),
                    ValueError("store failed event"),
                ],
            ),
            self.assertRaisesRegex(ValueError, "store failed event"),
        ):
            self.worker._on_messages([self._message(b'{"name": "ok"}')])
