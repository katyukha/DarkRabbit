from odoo import fields, models

from odoo.addons.dark_rabbit import dark_rabbit_handler


class TestDarkRabbitHandler(models.Model):
    _name = "test.dark.rabbit.handler"
    _inherit = "dark.rabbit.handler.mixin"

    body = fields.Text()

    @dark_rabbit_handler("Test Handler")
    def _on_dark_rabbit_event(self, event):
        self.create(
            {
                "body": event.read_as_json()["body"],
            }
        )

    @dark_rabbit_handler(
        "Test Handler (correlated)",
        correlation_id_path="data.uuid",
        app_id_path="data.source",
    )
    def _on_dark_rabbit_event_correlated(self, event):
        self.create({"body": event.body})
