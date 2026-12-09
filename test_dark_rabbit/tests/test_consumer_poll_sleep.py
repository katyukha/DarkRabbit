from unittest import mock

from odoo.tests.common import TransactionCase

from odoo.addons.dark_rabbit.services import consumer_worker
from odoo.addons.dark_rabbit.services.consumer_worker import (
    POLLING_CYCLE_INTERVAL,
    DarkRabbitConsumerWorker,
)


class FakeRegistry:
    """Stands in for DarkConnectionPool: delivers queued messages per poll."""

    def __init__(self, worker):
        self._worker = worker
        self.messages = []

    def process_data_events(self):
        while self.messages:
            self._worker._on_message(self.messages.pop(0))


class TestConsumerPollSleep(TransactionCase):
    """Pause between polling cycles only when the cycle handled nothing."""

    def setUp(self):
        super().setUp()
        # Built without the background-service __init__: no threads, no broker.
        self.worker = object.__new__(DarkRabbitConsumerWorker)
        self.worker._reload_timestamp = None
        self.worker._got_message = False
        # Not self.registry: TransactionCase uses that name for Odoo's registry
        self.pool = FakeRegistry(self.worker)
        self.worker._consumer_registry = self.pool

        patcher = mock.patch.object(consumer_worker, "call_with_concurrency_retry")
        self.handle = patcher.start()
        self.addCleanup(patcher.stop)

    def test_idle_cycle_sleeps(self):
        self.worker.run_service()
        self.assertEqual(self.worker.get_sleep_timeout(), POLLING_CYCLE_INTERVAL)
        self.handle.assert_not_called()

    def test_cycle_with_message_does_not_sleep(self):
        self.pool.messages = ["msg"]
        self.worker.run_service()
        self.assertEqual(self.worker.get_sleep_timeout(), 0)
        self.handle.assert_called_once()

        # Next idle cycle pauses again
        self.worker.run_service()
        self.assertEqual(self.worker.get_sleep_timeout(), POLLING_CYCLE_INTERVAL)
