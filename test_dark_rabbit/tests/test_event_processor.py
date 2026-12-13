import contextlib
import json
import logging
from types import SimpleNamespace
from unittest.mock import Mock, patch

from psycopg2 import errors

from odoo import SUPERUSER_ID, api, sql_db
from odoo.tests.common import TransactionCase
from odoo.tools import SQL, mute_logger

from odoo.addons.dark_rabbit.models import event as event_module
from odoo.addons.dark_rabbit.services import processor_service, processor_worker
from odoo.addons.dark_rabbit.services.processor_worker import (
    MAX_TRIES,
    POLLING_INTERVAL,
    RETRY_DELAY,
    DarkRabbitProcessorWorker,
)
from odoo.addons.dark_rabbit.tools.dark_consumer import DarkRabbitMessage

EVENT_LOGGER = "odoo.addons.dark_rabbit.models.event"
WORKER_LOGGER = "odoo.addons.dark_rabbit.services.processor_worker"


def _ordering_key(field):
    """Run with ``field`` as dark_rabbit_ordering_key in the server config"""
    return patch.dict(event_module.config.options, dark_rabbit_ordering_key=field)


def _message(body, queue, handler, app_id=None) -> DarkRabbitMessage:
    """A message as the consumer gets it, with ``{"body": body}`` as body"""
    return DarkRabbitMessage(
        channel=None,
        method=SimpleNamespace(routing_key="processor.test", delivery_tag=1),
        properties=SimpleNamespace(
            correlation_id=None,
            app_id=app_id,
            message_id=f"processor-test-{body}",
            type=None,
            timestamp=None,
            content_type="application/json",
        ),
        body=json.dumps({"body": body}),
        connection_id=queue.connection_id.id,
        queue_id=queue.id,
        handler_id=handler.id if handler else None,
    )


class TestEventProcessor(TransactionCase):
    """Stored events wait for the processor, which runs their handlers in
    batches."""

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
            {"name": "Processor test", "code": "processor-test", "host": "localhost"}
        )
        self.queue = self.env["dark.rabbit.queue"].create(
            {"connection_id": self.connection.id, "queue_name": "processor.test"}
        )
        # The processor takes pending events of the whole database: ones that
        # are already there would change the batches below
        self.Event.search([("state", "=", "pending")]).write({"state": "done"})

        self.worker = DarkRabbitProcessorWorker(
            "dark.rabbit.processor.service", self.env.cr.dbname
        )
        # The worker's transactions run inside the test's own
        self.worker.with_env = lambda: contextlib.nullcontext(self.env)

        # Bodies in the order their handlers ran; {body: [errors to raise]}
        self.handled = []
        self.errors = {}
        patcher = patch.object(
            type(self.Handler), "_on_dark_rabbit_event", side_effect=self._on_event
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _on_event(self, event):
        body = event.read_as_json()["body"]
        self.handled.append(body)
        self.Handler.create({"body": body})
        if self.errors.get(body):
            raise self.errors[body].pop(0)

    def _store(self, *bodies, handler=True, app_id=None, ordering_key=None):
        """Store events, with ``ordering_key`` as the ordering setting"""
        events = self.Event
        with _ordering_key(ordering_key):
            for body in bodies:
                events |= self.Event.store_message(
                    _message(
                        body,
                        self.queue,
                        self.handler if handler else None,
                        app_id=app_id,
                    )
                )
        return events

    def _kept_bodies(self):
        """Bodies of the records that handlers created and that were kept"""
        return self.Handler.search(
            [("body", "in", ("a", "b", "c"))], order="id"
        ).mapped("body")

    def test_store_message_does_not_run_handler(self):
        event = self._store("a")
        self.assertEqual(event.state, "pending")
        self.assertEqual(self.handled, [])

    def test_event_without_handler_is_unhandled(self):
        event = self._store("a", handler=False)
        self.assertEqual(event.state, "unhandled")
        self.worker.run_service()
        self.assertEqual(self.handled, [])

    def test_batch_runs_handlers_in_order(self):
        events = self._store("a", "b", "c")
        self.worker.run_service()
        self.assertEqual(self.handled, ["a", "b", "c"])
        self.assertEqual(events.mapped("state"), ["done"] * 3)
        self.assertTrue(all(events.mapped("processed_at")))
        # Other keys could have events left: look again at once
        self.assertEqual(self.worker.get_sleep_timeout(), 0)
        # Nothing is found: pause before looking again
        self.worker.run_service()
        self.assertEqual(self.worker.get_sleep_timeout(), POLLING_INTERVAL)

    def test_without_ordering_key_events_are_handled_in_stored_order(self):
        for body, app_id in (("a", "unit-x"), ("b", "unit-y"), ("c", "unit-x")):
            self._store(body, app_id=app_id)
        self.worker.run_service()
        self.assertEqual(self.handled, ["a", "b", "c"])

    def test_ordering_key_is_taken_from_configured_field(self):
        event = self._store("a", app_id="unit-x", ordering_key="app_id")
        self.assertEqual(event.ordering_key, "unit-x")
        event = self._store("b", app_id="unit-x", ordering_key="correlation_id")
        self.assertFalse(event.ordering_key)

    @mute_logger(EVENT_LOGGER)
    def test_invalid_ordering_key_is_ignored(self):
        event = self._store("a", app_id="unit-x", ordering_key="body")
        self.assertEqual(event.state, "pending")
        self.assertFalse(event.ordering_key)

    def test_batch_takes_one_key(self):
        self._store("a", app_id="unit-x", ordering_key="app_id")
        self._store("b", app_id="unit-y", ordering_key="app_id")
        self._store("c", app_id="unit-x", ordering_key="app_id")
        self.worker.run_service()
        self.assertEqual(self.handled, ["a", "c"])
        self.worker.run_service()
        self.assertEqual(self.handled, ["a", "c", "b"])

    def test_events_without_key_value_share_one_key(self):
        self._store("a", ordering_key="app_id")
        self._store("b", app_id="unit-y", ordering_key="app_id")
        self._store("c", ordering_key="app_id")
        self.worker.run_service()
        self.assertEqual(self.handled, ["a", "c"])

    def test_key_with_oldest_pending_event_goes_first(self):
        a = self._store("a", app_id="unit-x", ordering_key="app_id")
        b = self._store("b", app_id="unit-y", ordering_key="app_id")
        self._store("c", app_id="unit-x", ordering_key="app_id")
        self.assertEqual(self.Event._lock_pending(1), a)
        a.state = "done"
        # The next event of unit-x is newer than the one of unit-y
        self.assertEqual(self.Event._lock_pending(1), b)

    def test_processing_time_is_handler_duration(self):
        event = self._store("a")
        clock = SimpleNamespace(monotonic=Mock(side_effect=[10.0, 10.25]))
        with patch.object(event_module, "time", clock):
            event._process()
        self.assertAlmostEqual(event.processing_time, 0.25)

    @mute_logger(EVENT_LOGGER)
    def test_handler_error_fails_only_its_event(self):
        self.errors["b"] = [ValueError("bad b")]
        events = self._store("a", "b", "c")
        self.worker.run_service()
        self.assertEqual(events.mapped("state"), ["done", "failed", "done"])
        self.assertIn("bad b", events[1].error_msg)
        self.assertTrue(events[1].processed_at)
        # What the failed handler wrote is rolled back, the rest is kept
        self.assertEqual(self._kept_bodies(), ["a", "c"])

    def test_full_batch_is_followed_without_pause(self):
        events = self._store("a", "b", "c")
        with patch.object(processor_worker, "BATCH_SIZE", 2):
            self.worker.run_service()
            self.assertEqual(events.mapped("state"), ["done", "done", "pending"])
            self.assertEqual(self.worker.get_sleep_timeout(), 0)

            self.worker.run_service()
        self.assertEqual(events.mapped("state"), ["done"] * 3)
        self.assertEqual(self.handled, ["a", "b", "c"])

    def test_batch_ends_at_time_limit(self):
        events = self._store("a", "b")
        with patch.object(processor_worker, "BATCH_TIME_LIMIT", 0):
            self.worker.run_service()
        self.assertEqual(events.mapped("state"), ["done", "pending"])
        self.assertEqual(self.worker.get_sleep_timeout(), 0)

    @mute_logger(WORKER_LOGGER)
    def test_concurrency_error_is_retried_in_next_batch(self):
        self.errors["b"] = [errors.SerializationFailure()]
        events = self._store("a", "b", "c")

        self.worker.run_service()
        # The batch ends at "b": "a" is kept, "b" and "c" wait for the next one
        self.assertEqual(events.mapped("state"), ["done", "pending", "pending"])
        self.assertEqual(self._kept_bodies(), ["a"])
        self.assertGreaterEqual(self.worker.get_sleep_timeout(), RETRY_DELAY[0])
        self.assertLessEqual(self.worker.get_sleep_timeout(), RETRY_DELAY[1])

        self.worker.run_service()
        self.assertEqual(events.mapped("state"), ["done"] * 3)
        self.assertEqual(self.handled, ["a", "b", "b", "c"])
        self.assertEqual(self._kept_bodies(), ["a", "b", "c"])
        # A count is kept only for events that wait for a retry
        self.assertEqual(self.worker._concurrency_tries, {})

    @mute_logger(WORKER_LOGGER)
    def test_concurrency_error_fails_event_after_max_tries(self):
        self.errors["b"] = [errors.SerializationFailure() for _ in range(MAX_TRIES)]
        events = self._store("a", "b", "c")

        for _ in range(MAX_TRIES - 1):
            self.worker.run_service()
        self.assertEqual(events.mapped("state"), ["done", "pending", "pending"])

        self.worker.run_service()
        self.assertEqual(events.mapped("state"), ["done", "failed", "pending"])
        self.assertIn("SerializationFailure", events[1].error_msg)
        self.assertEqual(self.handled.count("b"), MAX_TRIES)
        self.assertEqual(self.worker._concurrency_tries, {})
        # The rest of the queue goes on right away
        self.assertEqual(self.worker.get_sleep_timeout(), 0)

        self.worker.run_service()
        self.assertEqual(events.mapped("state"), ["done", "failed", "done"])

    @mute_logger(EVENT_LOGGER)
    def test_summary_is_logged_after_interval(self):
        self.errors["b"] = [ValueError("bad b")]
        self.errors["c"] = [errors.SerializationFailure()]
        self._store("a", "b", "c")

        with self.assertLogs(WORKER_LOGGER, logging.INFO) as logs:
            # "a" is done, "b" failed, "c" waits for a retry
            self.worker.run_service()
            # "c" is done
            self.worker.run_service()
            with patch.object(processor_worker, "STATS_INTERVAL", 0):
                # Nothing is left and the interval has passed
                self.worker.run_service()
                # Nothing was processed since the summary
                self.worker.run_service()

        summaries = [line for line in logs.output if "Events processed" in line]
        self.assertEqual(len(summaries), 1)
        self.assertIn("Events processed: 3 (1 failed)", summaries[0])

    def _held_elsewhere(self, error: str):
        """Make the lock query fail as it does while another processor holds
        the pending events. ``error`` is a PostgreSQL condition name: the error
        comes from the database, so it aborts the transaction as the real one
        does."""
        execute = self.env.cr.execute

        def execute_held(query, *args, **kwargs):
            if isinstance(query, SQL) and "NOWAIT" in query.code:
                query = f"DO $$ BEGIN RAISE {error}; END $$"
            return execute(query, *args, **kwargs)

        return patch.object(self.env.cr, "execute", execute_held)

    def test_cycle_is_skipped_while_another_processor_holds_events(self):
        event = self._store("a")
        # Held: pause; just handled by another processor: try again at once
        for error, pause in (
            ("lock_not_available", POLLING_INTERVAL),
            ("serialization_failure", 0),
        ):
            with self.subTest(error=error):
                with (
                    self._held_elsewhere(error),
                    self.assertNoLogs(level=logging.ERROR),
                ):
                    self.worker.run_service()
                self.assertEqual(self.worker.get_sleep_timeout(), pause)
        # The transaction is still usable: the next cycle takes the event
        self.worker.run_service()
        self.assertEqual(event.state, "done")

    def test_failed_cycle_pauses(self):
        self.worker._sleep_timeout = 0
        with (
            patch.object(
                type(self.Event), "_lock_pending", side_effect=ValueError("cycle")
            ),
            self.assertRaises(ValueError),
        ):
            self.worker.run_service()
        self.assertEqual(self.worker.get_sleep_timeout(), POLLING_INTERVAL)

    @mute_logger(EVENT_LOGGER)
    def test_retry_handles_failed_event_and_skips_pending(self):
        self.errors["a"] = [ValueError("bad a")]
        failed = self._store("a")
        self.worker.run_service()
        self.assertEqual(failed.state, "failed")
        pending = self._store("b")

        (failed | pending).action_retry_handle()
        self.assertEqual(failed.state, "done")
        self.assertFalse(failed.error_msg)
        self.assertEqual(pending.state, "pending")
        self.assertEqual(self.handled, ["a", "a"])


class TestProcessorCount(TransactionCase):
    def _count(self, value=None):
        """Processor count with ``value`` as the setting, unset if None"""
        options = processor_service.config.options
        with patch.dict(options):
            options.pop("dark_rabbit_processors", None)
            if value is not None:
                options["dark_rabbit_processors"] = value
            return processor_service.get_processor_count()

    def test_one_processor_by_default(self):
        self.assertEqual(self._count(), 1)

    def test_processors_from_config(self):
        self.assertEqual(self._count("2"), 2)

    @mute_logger(processor_service.__name__)
    def test_invalid_processors_is_one(self):
        self.assertEqual(self._count("two"), 1)
        self.assertEqual(self._count("0"), 1)


class TestParallelProcessors(TransactionCase):
    """Processors in parallel transactions take different senders.

    Those transactions see only committed data, so the events are committed
    here and deleted at the end.
    """

    def setUp(self):
        super().setUp()
        self.db = sql_db.db_connect(self.env.cr.dbname)
        handler = self.env["dark.rabbit.handler"].search(
            [
                ("model_id.model", "=", "test.dark.rabbit.handler"),
                ("method_name", "=", "_on_dark_rabbit_event"),
            ]
        )
        # {body: event id}, in the order they were stored
        self.ids = {}
        with self.db.cursor() as cr:  # commits on exit
            env = api.Environment(cr, SUPERUSER_ID, {})
            queue = env["dark.rabbit.queue"].create(
                {
                    "connection_id": env["dark.rabbit.connection"]
                    .create(
                        {
                            "name": "Parallel processors test",
                            "code": "parallel-processors-test",
                            "host": "localhost",
                        }
                    )
                    .id,
                    "queue_name": "parallel.processors.test",
                }
            )
            for body, app_id in (("a", "unit-x"), ("b", "unit-y"), ("c", "unit-x")):
                with _ordering_key("app_id"):
                    event = env["dark.rabbit.event"].store_message(
                        _message(body, queue, handler, app_id=app_id)
                    )
                self.ids[body] = event.id
            connection_id, queue_id = queue.connection_id.id, queue.id
        # Runs after the transactions below are closed, which frees their locks
        self.addCleanup(self._delete, connection_id, queue_id)

    def _delete(self, connection_id, queue_id):
        with self.db.cursor() as cr:
            cr.execute(
                "DELETE FROM dark_rabbit_event WHERE id IN %s",
                [tuple(self.ids.values())],
            )
            cr.execute("DELETE FROM dark_rabbit_queue WHERE id = %s", [queue_id])
            cr.execute(
                "DELETE FROM dark_rabbit_connection WHERE id = %s", [connection_id]
            )

    def _transaction(self):
        """Environment of a new transaction, rolled back at the end"""
        cr = self.db.cursor()
        self.addCleanup(cr.close)
        return api.Environment(cr, SUPERUSER_ID, {})

    def _lock(self, env, limit=50):
        """Bodies of the events ``_lock_pending`` locks in ``env``"""
        ids = env["dark.rabbit.event"]._lock_pending(limit).ids
        return [body for body, event_id in self.ids.items() if event_id in ids]

    def test_parallel_transactions_take_different_senders(self):
        first, second, third = (self._transaction() for _ in range(3))
        self.assertEqual(self._lock(first), ["a", "c"])
        self.assertEqual(self._lock(second), ["b"])
        # Both senders are held
        self.assertEqual(self._lock(third), [])

    def test_sender_is_continued_after_commit(self):
        first, second = self._transaction(), self._transaction()
        self.assertEqual(self._lock(first, limit=1), ["a"])
        # unit-x is held through its oldest event, so its later one is skipped
        self.assertEqual(self._lock(second), ["b"])

        first["dark.rabbit.event"].browse(self.ids["a"]).state = "done"
        first.cr.commit()
        # A new transaction continues unit-x from its oldest pending event
        self.assertEqual(self._lock(self._transaction()), ["c"])

    def test_key_handled_after_snapshot_raises(self):
        first, second = self._transaction(), self._transaction()
        # The snapshot of "second" still has "a" pending
        second.cr.execute("SELECT 1")
        self.assertEqual(self._lock(first, limit=1), ["a"])
        first["dark.rabbit.event"].browse(self.ids["a"]).state = "done"
        first.cr.commit()
        with self.assertRaises(errors.SerializationFailure):
            second["dark.rabbit.event"]._lock_pending(50)
