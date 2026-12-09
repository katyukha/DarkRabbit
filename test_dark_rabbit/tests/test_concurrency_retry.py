import json
from types import SimpleNamespace
from unittest.mock import patch

from psycopg2 import errors

from odoo.tests.common import TransactionCase
from odoo.tools import mute_logger

from odoo.addons.dark_rabbit.tools.dark_consumer import DarkRabbitMessage

EVENT_LOGGER = "odoo.addons.dark_rabbit.models.event"


class TestHandleMessageConcurrency(TransactionCase):
    def setUp(self):
        super().setUp()
        self.Event = self.env["dark.rabbit.event"]
        self.Handler = self.env["test.dark.rabbit.handler"]
        self.handler = self.env["dark.rabbit.handler"].search(
            [
                ("model_id.model", "=", self.Handler._name),
                ("method_name", "=", "_on_dark_rabbit_event"),
            ]
        )
        self.assertEqual(len(self.handler), 1)
        self.connection = self.env["dark.rabbit.connection"].create(
            {"name": "Retry test", "code": "retry-test", "host": "localhost"}
        )
        self.queue = self.env["dark.rabbit.queue"].create(
            {"connection_id": self.connection.id, "queue_name": "retry.test"}
        )

    def _message(self, body="hello"):
        return DarkRabbitMessage(
            channel=None,
            method=SimpleNamespace(routing_key="retry.test", delivery_tag=1),
            properties=SimpleNamespace(
                correlation_id=None,
                message_id="retry-test-message",
                type=None,
                timestamp=None,
                content_type="application/json",
            ),
            body=json.dumps({"body": body}),
            connection_id=self.connection.id,
            queue_id=self.queue.id,
            handler_id=self.handler.id,
        )

    def _patch_handler(self, side_effect):
        return patch.object(
            type(self.Handler), "_on_dark_rabbit_event", side_effect=side_effect
        )

    def _handle(self, body="hello"):
        """Store the message and run its handler, as the processor does"""
        event = self.Event.store_message(self._message(body))
        event._process()
        return event

    def test_handled_message(self):
        event = self._handle("hello")
        self.assertEqual(event.state, "done")
        self.assertFalse(event.error)
        self.assertTrue(self.Handler.search([("body", "=", "hello")]))

    def test_concurrency_error_is_raised_for_retry(self):
        for error in (
            errors.SerializationFailure,
            errors.DeadlockDetected,
            errors.LockNotAvailable,
        ):
            with self.subTest(error=error.__name__):
                with (
                    self._patch_handler(error()),
                    self.assertRaises(error),
                ):
                    self._handle()

    @mute_logger(EVENT_LOGGER)
    def test_other_error_is_saved_on_event(self):
        with self._patch_handler(ValueError("boom")):
            event = self._handle()
        self.assertEqual(event.state, "failed")
        self.assertTrue(event.error)
        self.assertIn("boom", event.error_msg)

    def test_failed_message_is_saved_without_handling(self):
        with self._patch_handler(AssertionError("handler must not be called")):
            event = self.Event.handle_message_failed(
                self._message("lost"), errors.SerializationFailure("conflict")
            )
        self.assertEqual(event.state, "failed")
        self.assertTrue(event.error)
        self.assertIn("SerializationFailure", event.error_msg)
        self.assertEqual(event.handler_id, self.handler)
        self.assertEqual(event.read_as_json(), {"body": "lost"})
