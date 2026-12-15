import json
import logging
import time
import traceback

import psycopg2
from psycopg2 import errors

from odoo import api, fields, models
from odoo.service.model import PG_CONCURRENCY_EXCEPTIONS_TO_RETRY
from odoo.tools import SQL, config

from odoo.addons.base_field_big_int import BigInt

from ..tools.dark_consumer import DarkRabbitMessage

_logger = logging.getLogger(__name__)

# Event fields the ordering key may come from (see get_ordering_field)
ORDERING_FIELDS = ("app_id", "correlation_id", "routing_key", "message_type")


def get_ordering_field() -> str | None:
    """Event field whose value is the ordering key of new events.

    Set in the server config, for example ``dark_rabbit_ordering_key = app_id``.
    Unset by default: all events share one key, so they are handled in the
    order they were stored.
    """
    field = config.get("dark_rabbit_ordering_key") or None
    if field not in (None, *ORDERING_FIELDS):
        _logger.warning("Invalid value for dark_rabbit_ordering_key: %r", field)
        return None
    return field


def _storable_body(body: bytes | str) -> str:
    """Return the body as text PostgreSQL accepts.

    Bytes that are not valid UTF-8 and NUL characters are written as escapes
    (``\\xe9``, ``\\x00``). The bytes the sender sent stay readable, and a
    JSON body no longer parses, so a manual retry fails instead of handling
    an altered body.
    """
    if isinstance(body, bytes):
        body = body.decode("utf-8", errors="backslashreplace")
    return body.replace("\x00", "\\x00")


class DarkRabbitEvent(models.Model):
    _name = "dark.rabbit.event"
    _description = "Dark Rabbit: Event"
    _order = "create_date DESC, timestamp DESC"

    create_date = fields.Datetime(required=True, index=True, readonly=True)
    message_id = fields.Char(
        string="Message ID",
        index="btree_not_null",
        readonly=True,
        help="Message ID from message properties",
    )
    correlation_id = fields.Char(
        string="Correlation ID",
        readonly=True,
        index="btree_not_null",
        help="Correlation ID from message properties. "
        "If message properties do not provide one, "
        "then handler may find it in the body of the message.",
    )
    app_id = fields.Char(
        string="App ID",
        readonly=True,
        index="btree_not_null",
        help="App ID (the sender) from message properties. "
        "If message properties do not provide one, "
        "then handler may find it in the body of the message.",
    )
    timestamp = BigInt(
        index=True, readonly=True, help="Timestamp from message properties"
    )
    ordering_key = fields.Char(
        readonly=True,
        help="Events with the same key are handled one at a time, in the order "
        "they were stored; events with different keys may be handled in "
        "parallel. Taken from the field named by dark_rabbit_ordering_key in "
        "the server config; empty when it is not set or the field is empty.",
    )
    message_type = fields.Char(readonly=True, help="Type field from message properties")
    content_type = fields.Char(readonly=True, help="Content type of incoming message")
    connection_id = fields.Many2one(
        comodel_name="dark.rabbit.connection",
        required=True,
        index=True,
        ondelete="restrict",
        readonly=True,
    )
    queue_id = fields.Many2one(
        comodel_name="dark.rabbit.queue",
        required=True,
        index=True,
        readonly=True,
        ondelete="restrict",
    )
    handler_id = fields.Many2one(
        comodel_name="dark.rabbit.handler", required=False, readonly=True, index=True
    )
    routing_key = fields.Char(required=True, readonly=True)
    body = fields.Text(readonly=True)
    body_json_pretty = fields.Text(
        compute="_compute_body_json_pretty", readonly=True, store=False
    )

    error_msg = fields.Text(readonly=True)

    state = fields.Selection(
        [
            ("pending", "Pending"),
            ("done", "Done"),
            ("failed", "Failed"),
            ("unhandled", "Unhandled"),
        ],
        required=True,
        readonly=True,
        help="Pending: stored, the processor has not run its handler yet. "
        "Unhandled: its queue has no handler.",
    )
    processed_at = fields.Datetime(readonly=True, help="When the handler finished")
    processing_time = fields.Float(
        digits=(16, 6), readonly=True, help="Seconds the handler took"
    )

    @api.depends("body")
    def _compute_body_json_pretty(self):
        for record in self:
            try:
                pretty: str | bool = json.dumps(
                    json.loads(record.body), indent=4, ensure_ascii=False
                )
            except Exception:
                pretty = False
            record.body_json_pretty = pretty

    def init(self):
        res = super().init()
        self.env.cr.execute("""
            -- Failed events are few among all events
            CREATE INDEX IF NOT EXISTS dark_rabbit_event__failed__idx
                ON dark_rabbit_event (id)
                WHERE state = 'failed';

            -- Used by the processor to find each ordering key's pending events
            -- in id order (see _lock_pending); its expressions and condition
            -- must match the index's.
            CREATE INDEX IF NOT EXISTS dark_rabbit_event__pending_key__idx
                ON dark_rabbit_event ((coalesce(ordering_key, '')), id)
                WHERE state = 'pending';

            -- Handled events stay in the index above, slowing the processor
            -- down, until a vacuum removes them; by default that waits for
            -- 20% of the table to be dead.
            ALTER TABLE dark_rabbit_event SET (
                autovacuum_vacuum_scale_factor = 0,
                autovacuum_vacuum_threshold = 10000
            );
        """)
        return res

    @api.model
    def store_message(self, message: DarkRabbitMessage):
        """Save the message as an event, without running its handler.

        The processor service runs the handler later (see ``_process``).

        A message that cannot be stored as it is (for example a body that is
        not valid UTF-8) would come back on every redelivery and block the
        queue. It is stored as a failed event instead, with the parts of the
        body PostgreSQL cannot store as text escaped. Database errors are
        raised, so that the consumer requeues the message.
        """
        # TODO: Use SQL to ensure connect, queue and handler_id still exists
        # TODO: Avoid duplication, if message_id is available

        handler = self.env["dark.rabbit.handler"].browse(message.handler_id)
        correlation_id = message.properties.correlation_id
        if not correlation_id and handler:
            correlation_id = handler._dark_rabbit_get_correlation_id(message.body)
        app_id = message.properties.app_id
        if not app_id and handler:
            app_id = handler._dark_rabbit_get_app_id(message.body)

        values = {
            "connection_id": message.connection_id,
            "queue_id": message.queue_id,
            "routing_key": message.method.routing_key,
            "handler_id": message.handler_id,
            "state": "pending" if message.handler_id else "unhandled",
            "body": message.body,
            "correlation_id": correlation_id,
            "app_id": app_id,
            "message_id": message.properties.message_id,
            "message_type": message.properties.type,
            "timestamp": message.properties.timestamp,
            "content_type": message.properties.content_type,
        }
        if field := get_ordering_field():
            values["ordering_key"] = values[field]
        try:
            with self.env.cr.savepoint():
                return self.create(values)
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            # Database unreachable, connection lost or a concurrency error
            # (psycopg2 counts these as operational errors)
            raise
        except Exception as exc:
            _logger.error("Cannot store message %s", message, exc_info=True)
            values.update(
                state="failed",
                body=_storable_body(message.body),
                error_msg="".join(traceback.format_exception(exc)),
            )
            return self.create(values)

    @api.model
    def _handle_message__mark_error(self, event, exc: Exception):
        with self.env.cr.savepoint():
            event.write(
                {
                    "state": "failed",
                    "error_msg": "".join(traceback.format_exception(exc)),
                }
            )

    @api.model
    def _lock_pending(self, limit: int):
        """Lock and return up to ``limit`` pending events of one ordering key,
        oldest first.

        A transaction takes a key by locking its oldest pending event and skips
        keys other transactions (processors) hold, so each key's events are
        handled one transaction at a time, in the order they were stored. The
        locks last until the end of the transaction.

        :raises SerializationFailure: if another processor handled the key
            found after this transaction started; a new transaction can try
            at once
        """
        # The queries below must see states written through the ORM earlier in
        # this transaction
        self.flush_model(["state"])
        try:
            # The savepoint keeps the transaction usable after these errors,
            # which are expected, and so not logged, while another processor
            # works; rolling it back also releases a key taken here
            with self.env.cr.savepoint(flush=False):
                # NO KEY: the lock an update of non-key columns takes, which is
                # all the processor does. FOR UPDATE would also keep other
                # transactions from inserting rows that reference these events.
                # ARRAY: the heads are found first and locked by primary key,
                # whatever the planner estimates for the number of keys.
                self.env.cr.execute(
                    SQL("""
                        SELECT coalesce(ordering_key, '') FROM dark_rabbit_event
                         WHERE id = ANY(ARRAY(
                             SELECT min(id)
                               FROM dark_rabbit_event
                              WHERE state = 'pending'
                              GROUP BY coalesce(ordering_key, '')
                         ))
                         ORDER BY id
                         LIMIT 1
                           FOR NO KEY UPDATE SKIP LOCKED
                        """),
                    log_exceptions=False,
                )
                row = self.env.cr.fetchone()
                if not row:
                    return self.browse()
                # Other processors reach a key's events only through its oldest
                # one, locked above: nothing waits here
                self.env.cr.execute(
                    SQL(
                        """
                        SELECT id FROM dark_rabbit_event
                         WHERE state = 'pending'
                           AND coalesce(ordering_key, '') = %s
                         ORDER BY id
                         LIMIT %s
                           FOR NO KEY UPDATE NOWAIT
                        """,
                        row[0],
                        limit,
                    ),
                    log_exceptions=False,
                )
                # Before the savepoint is released on this cursor
                ids = [row[0] for row in self.env.cr.fetchall()]
        except errors.LockNotAvailable:
            # Events of the key are held by another processor
            return self.browse()
        return self.browse(ids)

    def _process(self):
        """Run the handler of this event and save the outcome on it.

        Concurrency errors (PG_CONCURRENCY_EXCEPTIONS_TO_RETRY) are raised
        with the handler's changes rolled back: a retry in the same
        transaction would fail the same way, so the caller retries the event
        in a new one. Other handler errors mark the event as failed.
        """
        self.ensure_one()
        values: dict = {"state": "done"}
        started = time.monotonic()
        try:
            with self.env.cr.savepoint():
                self.handler_id._dark_rabbit_handle_event(self)
        except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY:
            raise
        except Exception as exc:
            _logger.error("Cannot handle event %s", self.id, exc_info=True)
            values.update(
                state="failed",
                error_msg="".join(traceback.format_exception(exc)),
            )
        values.update(
            processed_at=fields.Datetime.now(),
            processing_time=time.monotonic() - started,
        )
        self.write(values)

    def action_retry_handle(self):
        """Run event handler one more time for events that has handler defined.

        Pending events are skipped: the processor runs them.
        """
        for record in self.search(
            [("id", "in", self.ids), ("state", "!=", "pending")],
            order="timestamp ASC, id ASC",
        ):
            if record.handler_id:
                started = time.monotonic()
                record.handler_id._dark_rabbit_handle_event(record)
                record.write(
                    {
                        "state": "done",
                        "error_msg": False,
                        "processed_at": fields.Datetime.now(),
                        "processing_time": time.monotonic() - started,
                    }
                )

    def read_as_json(self):
        return json.loads(self.body)
