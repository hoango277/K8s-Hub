"""The approval-plan trigger against a real PostgreSQL.

Runs the function exactly as migration e4f7a2b9c1d3 creates it, on a minimal
copy of the tables in a throwaway schema. Skipped unless
K8SHUB_TEST_POSTGRES_URL points at a disposable database (never lab1's), e.g.

    docker run --rm -d -p 55432:5432 -e POSTGRES_PASSWORD=test postgres:18
    K8SHUB_TEST_POSTGRES_URL=postgresql://postgres:test@localhost:55432/postgres
"""

from __future__ import annotations

import importlib.util
import os
import uuid
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

URL = os.environ.get("K8SHUB_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(
    not URL, reason="needs K8SHUB_TEST_POSTGRES_URL (a throwaway PostgreSQL)"
)

MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "migrations/versions/e4f7a2b9c1d3_approval_plan_allows_fk_set_null.py"
)

TABLES = """
CREATE TABLE users (id uuid PRIMARY KEY);
CREATE TABLE chat_threads (id uuid PRIMARY KEY);
CREATE TABLE approvals (
  id uuid PRIMARY KEY,
  plan jsonb, plan_digest text, kind text, namespace text, target text, danger text,
  requested_by uuid REFERENCES users(id) ON DELETE SET NULL,
  requested_by_email text, risk_flags jsonb,
  thread_id uuid REFERENCES chat_threads(id) ON DELETE SET NULL,
  expires_at timestamptz, diff text, dry_run_output text, status text
);
CREATE TRIGGER approval_plan_immutable BEFORE UPDATE ON approvals
  FOR EACH ROW EXECUTE FUNCTION protect_approval_plan();
"""


def _upgrade_sql() -> str:
    spec = importlib.util.spec_from_file_location("approval_plan_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    statements: list[str] = []
    module.op = NS(execute=statements.append)
    module.upgrade()
    [sql] = statements
    return sql


@pytest.fixture
async def db():
    import asyncpg

    conn = await asyncpg.connect(URL)
    schema = f"approval_trigger_{uuid.uuid4().hex[:8]}"
    await conn.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")
    try:
        # search_path points at the throwaway schema, so the function lands there too.
        await conn.execute(_upgrade_sql())
        await conn.execute(TABLES)
        yield conn
    finally:
        await conn.execute(f"DROP SCHEMA {schema} CASCADE")
        await conn.close()


async def _approval(db, *, thread=True, user=True):
    user_id = uuid.uuid4() if user else None
    thread_id = uuid.uuid4() if thread else None
    if user_id:
        await db.execute("INSERT INTO users VALUES ($1)", user_id)
    if thread_id:
        await db.execute("INSERT INTO chat_threads VALUES ($1)", thread_id)
    approval_id = uuid.uuid4()
    await db.execute(
        "INSERT INTO approvals"
        " (id, plan, kind, requested_by, requested_by_email, thread_id, status)"
        " VALUES ($1, '{\"ops\": []}', 'scale', $2, 'eng@example.com', $3, 'pending')",
        approval_id, user_id, thread_id,
    )
    return approval_id, user_id, thread_id


async def test_deleting_the_conversation_keeps_the_approval(db):
    approval_id, _, thread_id = await _approval(db)
    await db.execute("DELETE FROM chat_threads WHERE id = $1", thread_id)
    row = await db.fetchrow("SELECT thread_id, plan FROM approvals WHERE id = $1", approval_id)
    assert row["thread_id"] is None and row["plan"] is not None


async def test_deleting_the_requester_keeps_the_approval(db):
    approval_id, user_id, _ = await _approval(db)
    await db.execute("DELETE FROM users WHERE id = $1", user_id)
    sql = "SELECT requested_by FROM approvals WHERE id = $1"
    assert await db.fetchval(sql, approval_id) is None


async def test_deciding_is_still_allowed(db):
    approval_id, _, _ = await _approval(db)
    await db.execute("UPDATE approvals SET status = 'executed' WHERE id = $1", approval_id)
    sql = "SELECT status FROM approvals WHERE id = $1"
    assert await db.fetchval(sql, approval_id) == "executed"


@pytest.mark.parametrize(
    "change",
    [
        "plan = '{\"ops\": [1]}'",
        "kind = 'delete'",
        "thread_id = $2",  # moved to another conversation
        "requested_by = $2",  # reassigned to another user
    ],
)
async def test_the_plan_and_its_links_cannot_be_rewritten(db, change):
    import asyncpg

    approval_id, _, _ = await _approval(db)
    other = uuid.uuid4()
    await db.execute("INSERT INTO chat_threads VALUES ($1)", other)
    await db.execute("INSERT INTO users VALUES ($1)", other)
    args = (approval_id, other) if "$2" in change else (approval_id,)
    with pytest.raises(asyncpg.RaiseError, match="immutable"):
        await db.execute(f"UPDATE approvals SET {change} WHERE id = $1", *args)
