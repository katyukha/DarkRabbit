import logging

from odoo.tools import config

from odoo.addons.generic_background_service import BackgroundService

from .processor_worker import DarkRabbitProcessorWorker

_logger = logging.getLogger(__name__)


class DarkRabbitProcessorService(BackgroundService):
    _name = "dark.rabbit.processor.service"
    _require_module = "dark_rabbit"

    def get_worker_class(self):
        return DarkRabbitProcessorWorker


def get_processor_count() -> int:
    """Processors per database, each in its own process.

    Set in the server config, 1 by default::

        dark_rabbit_processors = 2
    """
    value = config.get("dark_rabbit_processors", 1)
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        _logger.warning("Invalid value for dark_rabbit_processors: %r", value)
        return 1


# Copies of the processor service: processors take different senders (App IDs).
# Classes extending dark.rabbit.processor.service do not reach the copies.
for _n in range(2, get_processor_count() + 1):
    type(
        f"DarkRabbitProcessor{_n}Service",
        (DarkRabbitProcessorService,),
        {"_name": f"dark.rabbit.processor.{_n}.service"},
    )
