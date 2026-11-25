"""Add temporal contact fences without rewriting legacy proposal or receipt bytes."""

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection


def migrate_contact_temporal_columns(connection: Connection) -> None:
    table = "chat_companion_contacts"
    inspector = inspect(connection)
    if not inspector.has_table(table):
        return
    columns = {column["name"] for column in inspector.get_columns(table)}
    if "origin_proposal_digest" not in columns:
        connection.execute(text(f"ALTER TABLE {table} ADD COLUMN origin_proposal_digest VARCHAR"))
    if "source_items_json" not in columns:
        connection.execute(text(f"ALTER TABLE {table} ADD COLUMN source_items_json TEXT NOT NULL DEFAULT '[]'"))
