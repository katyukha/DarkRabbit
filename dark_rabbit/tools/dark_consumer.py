import logging
import time
from collections.abc import Callable
from typing import Literal

from pika.adapters.blocking_connection import BlockingChannel
from pika.spec import Basic, BasicProperties

from .dark_connection_base import DarkRabbitConnectionBase

# One message at a time: on a failure or restart only this message is
# delivered again, so the order of events is kept.
DEFAULT_PREFETCH_COUNT = 1

#: Pause before a failed message is returned to the queue, so that a message
#: that keeps failing (e.g. database is down) does not loop without a break.
NACK_DELAY = 1  # seconds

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

    def ack(self) -> None:
        self.channel.basic_ack(delivery_tag=self.method.delivery_tag)

    def nack(self, requeue: bool = True) -> None:
        self.channel.basic_nack(delivery_tag=self.method.delivery_tag, requeue=requeue)

    def __str__(self) -> str:
        return (
            f"cid={self.connection_id}, qid={self.queue_id}, "
            f"hid={self.handler_id}, cn={self.channel}, "
            f"meth={self.method}, props={self.properties}, body={self.body}"
        )


MessageCallback = Callable[[DarkRabbitMessage], None]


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
        callback_on_message: MessageCallback,
        prefetch_count: int = DEFAULT_PREFETCH_COUNT,
    ) -> None:
        super().__init__(consumer_config)

        # Explicitely start connection
        self.connect()

        # This will start the connection
        self.channel.basic_qos(prefetch_count=prefetch_count)

        self._callback_on_message = callback_on_message

        self._delivery_tags = []

        # # Configure listening on specified queues
        for queue_config in self._config["listen_queues"]:
            self._delivery_tags += self.channel.basic_consume(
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

    @property
    def listened_queues(self):
        return self._listened_queues

    def _on_message(self, message: DarkRabbitMessage) -> None:
        try:
            self._callback_on_message(message)
        except Exception:
            _logger.error("Cannot process message %s", message, exc_info=True)
            time.sleep(NACK_DELAY)
            message.nack()
            # TODO: Compute fail rate, and if fail rate reaches dangerous
            # values (more than 5 seconds), then nack without requeue.
            # Possibly suspend consumer for some period of time.
        else:
            message.ack()

    def poll_events(self) -> None:
        self.process_data_events()
