from types import SimpleNamespace
from unittest import mock

from odoo.tests.common import BaseCase
from odoo.tools import mute_logger

from odoo.addons.dark_rabbit.tools import dark_consumer
from odoo.addons.dark_rabbit.tools.dark_consumer import DarkRabbitConsumer

CONSUMER_LOGGER = "odoo.addons.dark_rabbit.tools.dark_consumer"


class FakeBrokerConnection:
    """Stands in for pika's connection: delivers ``bodies`` in one polling call."""

    is_closed = False

    def __init__(self, channel):
        self._channel = channel
        self._tag = 0
        self.bodies = []

    def process_data_events(self, time_limit=None):
        bodies, self.bodies = self.bodies, []
        on_message = self._channel.basic_consume.call_args.kwargs["on_message_callback"]
        for body in bodies:
            self._tag += 1
            on_message(
                self._channel, SimpleNamespace(delivery_tag=self._tag), None, body
            )

    def close(self):
        self.is_closed = True


class TestConsumerBatch(BaseCase):
    """Messages of one polling call are handled and confirmed together."""

    def setUp(self):
        super().setUp()
        self.channel = mock.Mock(is_closed=False)
        self.broker = FakeBrokerConnection(self.channel)
        self.batches = []
        self.error = None

        def connect(consumer):
            consumer._connection = self.broker
            consumer._channel = self.channel
            consumer._suspended = False

        config = {
            "connection_id": 1,
            "listen_queues": [
                {
                    "queue_name": "batch.test",
                    "queue_id": 1,
                    "handler_id": 1,
                    "listen_exclusive": False,
                }
            ],
        }
        with mock.patch.object(DarkRabbitConsumer, "connect", connect):
            self.consumer = DarkRabbitConsumer(config, self._on_messages)

        patcher = mock.patch.object(dark_consumer.time, "sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def _on_messages(self, messages):
        # Confirmed only after they are handled
        self.channel.basic_ack.assert_not_called()
        self.batches.append([m.body for m in messages])
        if self.error:
            raise self.error

    def test_batch_is_confirmed_once(self):
        self.broker.bodies = [b"1", b"2", b"3"]
        self.consumer.process_data_events()
        self.assertEqual(self.batches, [[b"1", b"2", b"3"]])
        self.channel.basic_ack.assert_called_once_with(delivery_tag=3, multiple=True)
        self.assertFalse(self.broker.is_closed)

    def test_next_call_starts_a_new_batch(self):
        self.broker.bodies = [b"1", b"2"]
        self.consumer.process_data_events()
        self.channel.basic_ack.reset_mock()
        self.broker.bodies = [b"3"]
        self.consumer.process_data_events()
        self.assertEqual(self.batches, [[b"1", b"2"], [b"3"]])
        self.channel.basic_ack.assert_called_once_with(delivery_tag=3, multiple=True)

    def test_no_messages(self):
        self.consumer.process_data_events()
        self.assertEqual(self.batches, [])
        self.channel.basic_ack.assert_not_called()

    @mute_logger(CONSUMER_LOGGER)
    def test_failed_batch_closes_the_connection(self):
        """The broker then returns the unconfirmed messages to the queue."""
        self.error = ValueError("database is down")
        self.broker.bodies = [b"1", b"2"]
        self.consumer.process_data_events()
        self.channel.basic_ack.assert_not_called()
        self.sleep.assert_called_once()
        self.channel.close.assert_called_once()
        self.assertTrue(self.broker.is_closed)
