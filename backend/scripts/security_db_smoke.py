"""Exercise the real PostgreSQL migration/trigger in a disposable schema.

Run from backend: python scripts/security_db_smoke.py
Never migrates the application's public schema or touches existing rows.
"""

import asyncio
import importlib.util
import json
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings


async def main():
    url = get_settings().DATABASE_URL
    if urlsplit(url).hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise RuntimeError("This smoke test only runs against local PostgreSQL")
    schema = "security_smoke_" + uuid.uuid4().hex
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    async with engine.begin() as conn:
        await conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("CREATE TABLE chat_threads(id uuid PRIMARY KEY)")
            await conn.exec_driver_sql(
                "CREATE TABLE messages(thread_id uuid, role text, content text)"
            )
            await conn.exec_driver_sql("""CREATE TABLE approvals(
              id uuid PRIMARY KEY, plan jsonb, kind text, namespace text, target text,
              danger text, requested_by uuid, requested_by_email text, risk_flags jsonb,
              thread_id uuid, expires_at timestamptz, diff text, dry_run_output text, status text)""")
            await conn.exec_driver_sql(
                "INSERT INTO chat_threads VALUES ('00000000-0000-0000-0000-000000000001')"
            )
            await conn.exec_driver_sql(
                "INSERT INTO messages VALUES ('00000000-0000-0000-0000-000000000001','assistant','old context')"
            )
            await conn.exec_driver_sql(
                "INSERT INTO approvals(id,plan,status) VALUES ('00000000-0000-0000-0000-000000000001','{}','pending')"
            )
            path = (
                Path(__file__).resolve().parents[1]
                / "migrations/versions/d28a6c9e4102_security_plan_binding.py"
            )
            spec = importlib.util.spec_from_file_location("security_migration", path)
            migration = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(migration)

            def upgrade(sync_conn):
                with Operations.context(MigrationContext.configure(sync_conn)):
                    migration.upgrade()

            await conn.run_sync(upgrade)
            assert (
                await conn.exec_driver_sql("SELECT status FROM approvals")
            ).scalar_one() == "expired"
            flags = (
                await conn.exec_driver_sql("SELECT security_flags FROM chat_threads")
            ).scalar_one()
            if isinstance(flags, str):
                flags = json.loads(flags)
            assert flags[0]["status"] == "unscanned"
        async with engine.begin() as conn:
            await conn.exec_driver_sql("UPDATE approvals SET status='rejected'")
        for assignment in [
            "plan='{}'::jsonb || '{\"tampered\":true}'::jsonb",
            "plan_digest='changed'",
            "risk_flags='[]'::jsonb",
            "namespace='other'",
        ]:
            refused = False
            try:
                async with engine.begin() as conn:
                    await conn.exec_driver_sql("UPDATE approvals SET " + assignment)
            except Exception as exc:
                if "Approval plan is immutable" not in str(exc):
                    raise
                refused = True
            assert refused, assignment
        print(
            "PASS: isolated PostgreSQL migration; legacy approvals expire; history unscanned; immutable plan/hash/risk/namespace; status update allowed"
        )
    finally:
        # Generated identifier is validated before the only recursive cleanup.
        assert schema.startswith("security_smoke_") and schema[15:].isalnum()
        async with engine.begin() as conn:
            await conn.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
