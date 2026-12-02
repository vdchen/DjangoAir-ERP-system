"""Reusable zero-downtime migration helpers for PostgreSQL (with SQLite test fallback)."""

from __future__ import annotations

from collections.abc import Callable


def create_index_concurrently(
    *,
    index_name: str,
    table_name: str,
    columns_sql: str,
    unique: bool = False,
    where_sql: str | None = None,
) -> tuple[Callable, Callable]:
    """Return (forwards, backwards) RunPython callables creating an index concurrently on PostgreSQL.

    Must be used inside a migration with `atomic = False` wrapped in `SeparateDatabaseAndState`.
    Falls back to standard `CREATE [UNIQUE] INDEX IF NOT EXISTS` on SQLite for fast unit tests.
    """
    unique_kw = "UNIQUE " if unique else ""
    where_clause = f" WHERE {where_sql}" if where_sql else ""

    def forwards(apps, schema_editor):
        if schema_editor.connection.vendor == "postgresql":
            sql = (
                f'CREATE {unique_kw}INDEX CONCURRENTLY IF NOT EXISTS "{index_name}" '
                f'ON "{table_name}" ({columns_sql}){where_clause}'
            )
        else:
            sql = (
                f'CREATE {unique_kw}INDEX IF NOT EXISTS "{index_name}" '
                f'ON "{table_name}" ({columns_sql}){where_clause}'
            )
        schema_editor.execute(sql)

    def backwards(apps, schema_editor):
        if schema_editor.connection.vendor == "postgresql":
            schema_editor.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{index_name}"')
        else:
            schema_editor.execute(f'DROP INDEX IF EXISTS "{index_name}"')

    return forwards, backwards


def add_check_constraint_not_valid(
    *,
    table_name: str,
    constraint_name: str,
    check_sql: str,
) -> tuple[Callable, Callable]:
    """Return (forwards, backwards) RunPython callables adding a PostgreSQL CHECK constraint safely.

    Uses two-phase `ADD CONSTRAINT ... NOT VALID` + `VALIDATE CONSTRAINT` to avoid blocking
    concurrent reads/writes with an `ACCESS EXCLUSIVE` full-table scan. No-op on SQLite.
    """

    def forwards(apps, schema_editor):
        if schema_editor.connection.vendor != "postgresql":
            return
        with schema_editor.connection.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM pg_constraint WHERE conname = %s",
                [constraint_name],
            )
            exists = cursor.fetchone() is not None
        if not exists:
            schema_editor.execute(
                f'ALTER TABLE "{table_name}" ADD CONSTRAINT "{constraint_name}" '
                f"CHECK ({check_sql}) NOT VALID"
            )
        schema_editor.execute(
            f'ALTER TABLE "{table_name}" VALIDATE CONSTRAINT "{constraint_name}"'
        )

    def backwards(apps, schema_editor):
        if schema_editor.connection.vendor != "postgresql":
            return
        schema_editor.execute(
            f'ALTER TABLE "{table_name}" DROP CONSTRAINT IF EXISTS "{constraint_name}"'
        )

    return forwards, backwards
