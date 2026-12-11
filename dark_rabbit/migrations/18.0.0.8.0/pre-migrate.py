from odoo.tools import sql


def migrate(cr, version):
    if sql.column_exists(cr, "dark_rabbit_event", "state"):
        return

    # Added here rather than by Odoo: Odoo would add the column empty and fill
    # it with a full-table UPDATE, which rewrites every row and every index of
    # this large table. A constant default is stored in the catalog instead, so
    # existing events read 'done' at once. The default is dropped afterwards,
    # so new events get their state only from the ORM.
    #
    # Events without a handler are not marked 'unhandled': deleting a handler
    # also clears it on the events it handled, so they cannot be told apart.
    cr.execute("""
        ALTER TABLE dark_rabbit_event
            ADD COLUMN state varchar NOT NULL DEFAULT 'done';
        ALTER TABLE dark_rabbit_event ALTER COLUMN state DROP DEFAULT;
        UPDATE dark_rabbit_event SET state = 'failed' WHERE error;
    """)
