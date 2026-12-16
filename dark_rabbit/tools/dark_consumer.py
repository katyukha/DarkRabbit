import logging
import time
from collections.abc import Callable
from typing import Literal

from pika.adapters.blocking_connection import BlockingChannel
from pika.spec import Basic, BasicProperties

from .dark_connection_base import (
    DEFAULT_PROCESS_EVENTS_TIME_LIMIT,
    DarkRabbitConnectionBase,
)

# Unconfirmed messages the broker may send per queue: the most messages of one
# queue stored in one batch, and delivered again after a crash.
DEFAULT_PREFETCH_COUNT = 50

#: Pause before a failed batch is returned to the queue, so that a batch
#: that keeps failing (e.g. database is down) does not loop without a break.
REQUEUE_DELAY = 1  # seconds

_logger = logging.getLogger(__name__)


class DarkRabbitMessage:
    """Just a wrapper for RabbitMQ message"""

    def __init__(
        self,
        channel: BlockingChannel,
        method: Basic.Deliver,
        properties: BasicProperties,
        body: bytes,
        connection_id: int,
        queue_id: int,
        # False when the queue has no handler
        handler_id: int | Literal[False],
    ) -> None:
        self.channel = channel
        self.method = method
        self.properties = properties
        self.body = body
        self.connection_id = connection_id
        self.queue_id = queue_id
        self.handler_id = handler_id

    def ack(self, multiple: bool = False) -> None:
        """Confirm the message; with ``multiple``, all earlier ones too"""
        self.channel.basic_ack(delivery_tag=self.method.delivery_tag, multiple=multiple)

    def __str__(self) -> str:
        return (
            f"cid={self.connection_id}, qid={self.queue_id}, "
            f"hid={self.handler_id}, cn={self.channel}, "
            f"meth={self.method}, props={self.properties}, body={self.body!r}"
        )


MessageCallback = Callable[[DarkRabbitMessage], None]
BatchCallback = Callable[[list[DarkRabbitMessage]], None]


class DarkRabbitCallBack:
    """Wrapper around callbacks to provide extrainfo (connection and queue)"""

    def __init__(
        self,
        connection_id: int,
        queue_id: int,
        handler_id: int | Literal[False],
        callback: MessageCallback,
    ) -> None:
        self._connection_id = connection_id
        self._queue_id = queue_id
        self._handler_id = handler_id
        self._callback = callback

    def __call__(
        self,
        channel: BlockingChannel,
        method: Basic.Deliver,
        properties: BasicProperties,
        body: bytes,
    ) -> None:
        message = DarkRabbitMessage(
            channel,
            method,
            properties,
            body,
            self._connection_id,
            self._queue_id,
            self._handler_id,
        )
        return self._callback(message)


class DarkRabbitConsumer(DarkRabbitConnectionBase):
    """For each connection, we run single consumer,
    that is responnsible for handling all the messages
    """

    # TODO: Move prefetch count in connection or queue config
    def __init__(
        self,
        consumer_config: dict,
        callback_on_messages: BatchCallback,
        prefetch_count: int = DEFAULT_PREFETCH_COUNT,
    ) -> None:
        super().__init__(consumer_config)

        self._callback_on_messages = callback_on_messages
        # Messages received in the current polling call, oldest first
        self._batch: list[DarkRabbitMessage] = []

        # Explicitely start connection
        self.connect()

        # This will start the connection
        self.channel.basic_qos(prefetch_count=prefetch_count)

        # # Configure listening on specified queues
        for queue_config in self._config["listen_queues"]:
            self.channel.basic_consume(
                queue=queue_config["queue_name"],
                on_message_callback=DarkRabbitCallBack(
                    connection_id=self._config["connection_id"],
                    queue_id=queue_config["queue_id"],
                    handler_id=queue_config["handler_id"],
                    callback=self._on_message,
                ),
                exclusive=queue_config["listen_exclusive"],
                auto_ack=False,
            )

    def _on_message(self, message: DarkRabbitMessage) -> None:
        self._batch.append(message)

    def process_data_events(
        self, time_limit: float = DEFAULT_PROCESS_EVENTS_TIME_LIMIT
    ) -> None:
        """Wait for messages and handle those that arrived as one batch.

        Waiting ends as soon as any arrive, so a batch grows only when
        messages come faster than they are handled.
        """
        super().process_data_events(time_limit=time_limit)
        batch, self._batch = self._batch, []
        if not batch:
            return
        try:
            self._callback_on_messages(batch)
        except Exception:
            _logger.error("Cannot process %s messages", len(batch), exc_info=True)
            time.sleep(REQUEUE_DELAY)
            # The broker returns unconfirmed messages to the queue, and the
            # pool reconnects. A nack would not do: newer messages may already
            # be on their way, so they would be stored first, and confirming
            # them would also confirm this batch.
            self.close()
        else:
            batch[-1].ack(multiple=True)

    def poll_events(self) -> None:
        self.process_data_events()
