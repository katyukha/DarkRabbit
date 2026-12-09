import json
import logging
import traceback

from odoo import api, fields, models
from odoo.service.model import PG_CONCURRENCY_EXCEPTIONS_TO_RETRY

from odoo.addons.base_field_big_int import BigInt

from ..tools.dark_consumer import DarkRabbitMessage

_logger = logging.getLogger(__name__)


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
    timestamp = BigInt(
        index=True, readonly=True, help="Timestamp from message properties"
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

    error = fields.Boolean(readonly=True)
    error_msg = fields.Text(readonly=True)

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
            CREATE INDEX IF NOT EXISTS dark_rabbit_event__error__idx
                ON dark_rabbit_event (id)
                WHERE error = True;
        """)
        return res

    @api.model
    def _handle_message__create_event(
        self, message: DarkRabbitMessage, body: bytes | str | None = None
    ):
        """Store the message as an event.

        :param body: body to store instead of the message's own
        """
        # TODO: Use SQL to ensure connect, queue and handler_id still exists
        # TODO: Avoid duplication, if message_id is available

        correlation_id = message.properties.correlation_id
        if not correlation_id and message.handler_id:
            correlation_id = (
                self.env["dark.rabbit.handler"]
                .browse(message.handler_id)
                ._dark_rabbit_get_correlation_id(message.body)
            )

        return self.create(
            {
                "connection_id": message.connection_id,
                "queue_id": message.queue_id,
                "routing_key": message.method.routing_key,
                "handler_id": message.handler_id,
                "body": message.body if body is None else body,
                "correlation_id": correlation_id,
                "message_id": message.properties.message_id,
                "message_type": message.properties.type,
                "timestamp": message.properties.timestamp,
                "content_type": message.properties.content_type,
            }
        )

    @api.model
    def _handle_message__mark_error(self, event, exc: Exception):
        with self.env.cr.savepoint():
            event.write(
                {
                    "error": True,
                    "error_msg": "".join(traceback.format_exception(exc)),
                }
            )

    @api.model
    def handle_message(self, message: DarkRabbitMessage):
        """Save the message as an event and run its handler.

        Concurrency errors (PG_CONCURRENCY_EXCEPTIONS_TO_RETRY) are raised,
        so that the caller can retry the whole message in a new
        transaction. Other handler errors are saved on the event.
        """
        event = self._handle_message__create_event(message)

        if event.handler_id:
            try:
                with self.env.cr.savepoint():
                    event.handler_id._dark_rabbit_handle_event(event)
            except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY:
                raise
            except Exception as exc:
                _logger.error("Cannot handle message %s", message, exc_info=True)
                self._handle_message__mark_error(event, exc)
        return event

    @api.model
    def handle_message_failed(self, message: DarkRabbitMessage, exc: Exception):
        """Save the message as a failed event, without running its handler.

        Used when the message could not be handled even after retries, or
        could not be stored as it is. The parts of the body PostgreSQL cannot
        store as text are escaped.
        """
        event = self._handle_message__create_event(
            message, body=_storable_body(message.body)
        )
        self._handle_message__mark_error(event, exc)
        return event

    def action_retry_handle(self):
        """Run event handler one more time for events that has handler defined"""
        for record in self.search(
            [("id", "in", self.ids)], order="timestamp ASC, id ASC"
        ):
            if record.handler_id:
                record.handler_id._dark_rabbit_handle_event(record)
                record.write(
                    {
                        "error": False,
                        "error_msg": False,
                    }
                )

    def read_as_json(self):
        return json.loads(self.body)
