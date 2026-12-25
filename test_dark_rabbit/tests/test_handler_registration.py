from odoo.tests.common import TransactionCase, tagged


# Handlers are registered when the registry is fully loaded
@tagged("post_install", "-at_install")
class TestHandlerRegistration(TransactionCase):
    def test_handler_is_searchable_by_code(self):
        model_name = "test.dark.rabbit.handler"
        method_name = "_on_dark_rabbit_event"

        handler = self.env["dark.rabbit.handler"].search(
            [("handler_code", "=", f"{model_name}:{method_name}")]
        )

        self.assertEqual(len(handler), 1)
        self.assertEqual(handler.model_name, model_name)
        self.assertEqual(handler.method_name, method_name)
