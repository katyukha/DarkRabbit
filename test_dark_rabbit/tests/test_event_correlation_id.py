import json
from types import SimpleNamespace

from odoo.tests.common import TransactionCase, tagged


# Handlers are registered when the registry is fully loaded
@tagged("post_install", "-at_install")
class TestEventCorrelationId(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.connection = cls.env["dark.rabbit.connection"].create(
            {
                "name": "DemoLocalConn",
                "code": "demo-local-conn",
                "host": "localhost",
                "port": 5672,
                "user": "dark.rabbit",
                "password": "dark.rabbit",
            }
        )
        cls.handler = cls._find_handler("_on_dark_rabbit_event_correlated")
        cls.queue = cls.env["dark.rabbit.queue"].create(
            {
                "connection_id": cls.connection.id,
                "queue_name": "test.dark.rabbit.correlated",
                "handler_id": cls.handler.id,
            }
        )

    @classmethod
    def _find_handler(cls, method_name):
        handler = cls.env["dark.rabbit.handler"].search(
            [
                ("model_id.model", "=", "test.dark.rabbit.handler"),
                ("method_name", "=", method_name),
            ]
        )
        handler.ensure_one()
        return handler

    def _handle_message(self, body, correlation_id=None, handler=None, app_id=None):
        """Feed message to dark rabbit and return event created for it"""
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        message = SimpleNamespace(
            connection_id=self.connection.id,
            queue_id=self.queue.id,
            handler_id=(handler or self.handler).id,
            body=body,
            method=SimpleNamespace(routing_key="test"),
            properties=SimpleNamespace(
                correlation_id=correlation_id,
                app_id=app_id,
                message_id=None,
                type=None,
                timestamp=None,
                content_type=None,
            ),
        )
        events_before = self.env["dark.rabbit.event"].search([])
        self.env["dark.rabbit.event"].store_message(message)
        event = self.env["dark.rabbit.event"].search([]) - events_before
        event.ensure_one()
        return event

    def test_correlation_id_from_body(self):
        event = self._handle_message({"body": "b", "data": {"uuid": "abc-42"}})
        self.assertEqual(event.correlation_id, "abc-42")

    def test_correlation_id_from_body_integer(self):
        event = self._handle_message({"body": "b", "data": {"uuid": 42}})
        self.assertEqual(event.correlation_id, "42")

    def test_correlation_id_from_properties_wins(self):
        event = self._handle_message(
            {"body": "b", "data": {"uuid": "abc-42"}}, correlation_id="from-props"
        )
        self.assertEqual(event.correlation_id, "from-props")

    def test_app_id_from_body(self):
        event = self._handle_message(
            {"body": "b", "data": {"uuid": "abc-42", "source": "unit-1"}},
            correlation_id="from-props",
        )
        self.assertEqual(event.app_id, "unit-1")

    def test_app_id_from_properties_wins(self):
        event = self._handle_message(
            {"body": "b", "data": {"source": "unit-1"}}, app_id="from-props"
        )
        self.assertEqual(event.app_id, "from-props")

    def test_handler_without_path_ignores_body(self):
        event = self._handle_message(
            {"body": "b", "data": {"uuid": "abc-42", "source": "unit-1"}},
            handler=self._find_handler("_on_dark_rabbit_event"),
        )
        self.assertFalse(event.correlation_id)
        self.assertFalse(event.app_id)

    def test_unusable_body_keeps_event(self):
        # Event must be stored even when correlation ID cannot be found
        for body in (
            b"not a json",
            ["data", "uuid"],
            {"body": "b"},
            {"body": "b", "data": "uuid"},
            {"body": "b", "data": {"uuid": {"nested": 1}}},
            {"body": "b", "data": {"uuid": True}},
            {"body": "b", "data": {"uuid": ""}},
        ):
            with self.subTest(body=body):
                event = self._handle_message(body)
                self.assertFalse(event.correlation_id)
