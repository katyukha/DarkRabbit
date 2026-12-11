from odoo.addons.generic_background_service import BackgroundService

from .processor_worker import DarkRabbitProcessorWorker


class DarkRabbitProcessorService(BackgroundService):
    _name = "dark.rabbit.processor.service"
    _require_module = "dark_rabbit"

    def get_worker_class(self):
        return DarkRabbitProcessorWorker
