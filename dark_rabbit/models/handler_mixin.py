from odoo import models, tools

from ..tools.dark_handler import find_dark_rabbit_handlers


class DarkRabbitHandlerMixin(models.AbstractModel):
    _name = "dark.rabbit.handler.mixin"
    _description = "Dark Rabbit: Handler Mixin"

    def _auto_init(self):
        res = super()._auto_init()

        cls = type(self)

        if cls._abstract and not getattr(cls, "_dark_rabbit_allow_handlers", False):
            # Do not look for handlers on abstract models
            return res

        @self.pool.post_init
        def _register_dark_rabbit_handlers():

            hmodel_id = self.sudo().env["ir.model"]._get(self._name).id
            handler_rows = []
            for method_name, handler_name in find_dark_rabbit_handlers(cls):
                handler_rows += [
                    (
                        hmodel_id,
                        method_name,
                        handler_name,
                        self._name,
                        f"{self._name}:{method_name}",
                    )
                ]

            # TODO: Handle also case when handlers were removed from module
            if not handler_rows:
                return

            # Raw SQL does not trigger stored computes,
            # so model_name and handler_code have to be set explicitly.
            self.env.cr.execute(
                tools.SQL(
                    (
                        "INSERT INTO %s (%s) VALUES %s "
                        "ON CONFLICT (model_id, method_name) "
                        "DO UPDATE SET name = EXCLUDED.name, "
                        "model_name = EXCLUDED.model_name, "
                        "handler_code = EXCLUDED.handler_code "
                        'RETURNING "id"'
                    ),
                    tools.SQL.identifier(self.env["dark.rabbit.handler"]._table),
                    tools.SQL(", ").join(
                        map(
                            tools.SQL.identifier,
                            [
                                "model_id",
                                "method_name",
                                "name",
                                "model_name",
                                "handler_code",
                            ],
                        )
                    ),
                    tools.SQL(", ").join(handler_rows),
                )
            )

        return res
