import logging

from odoo.tools import SQL

_logger = logging.getLogger(__name__)

OLD_INDEX = "dark_rabbit_event__pending__idx"
NEW_INDEX = "dark_rabbit_event__pending_key__idx"


def migrate(cr, version):
    """Drop the old pending events index, superseded by the ordering key one.

    post-migrate, and conditional: the replacement is created by the model's
    init(), which runs between pre- and post-migrate.
    """
    cr.execute("SELECT 1 FROM pg_indexes WHERE indexname = %s", (NEW_INDEX,))
    if not cr.fetchone():
        _logger.warning(
            "Keeping %s: its replacement %s is not present.", OLD_INDEX, NEW_INDEX
        )
        return

    _logger.info("Dropping %s, superseded by %s.", OLD_INDEX, NEW_INDEX)
    cr.execute(SQL("DROP INDEX IF EXISTS %s", SQL.identifier(OLD_INDEX)))
