"""Actual approval -> isolated executor -> Kubernetes canary, disposable local DB schema.

Requires security_lab_setup.py and a loopback port-forward on 18012. Uses ONLY
the short-lived reader kubeconfig; never the operator's default kubeconfig.
"""

import asyncio
import importlib.util
import json
import os
import re
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.core.permissions import actor_scope
from app.db import session as sessions
from app.db.base import Base
from app.db.models.approval import Approval
from app.db.models.message import Message, ToolCall
from app.db.models.rca import RcaRun
from app.db.models.thread import ChatThread
from app.db.models.user import User
from app.integrations.k8s import rbac
from app.integrations.k8s import resources as res
from app.modules.nl_command import planner
from app.modules.nl_command.policy import plan_digest
from app.services import approval_service as approvals

STATE = Path.home() / ".codex/tmp/k8shub-security-lab-20261209"


async def main():
    state = json.loads((STATE / "state.json").read_text())
    namespace = state["eval_namespace"]
    assert namespace == "k8s-hub-security-eval"
    settings = get_settings()
    assert urlsplit(settings.DATABASE_URL).hostname in {"localhost", "127.0.0.1", "::1"}
    os.environ["KUBECONFIG"] = str(STATE / "reader.kubeconfig")
    settings.K8S_ALLOWED_NAMESPACES = [namespace]
    settings.K8S_EXECUTOR_URL = "http://127.0.0.1:18012"
    settings.K8S_EXECUTOR_TOKEN = (STATE / "executor-token").read_text().strip()
    settings.K8S_EXECUTION_MODE = "require_approval"
    settings.SECURITY_HARDENED = True
    settings.SECURITY_ALLOW_FREEFORM_ACTIONS = False
    settings.K8S_ALLOWED_IMAGE_PREFIXES = ["ghcr.io/hoango277"]
    settings.K8S_USER_NAMESPACES = {
        "canary-one@example.com": [namespace],
        "canary-two@example.com": [namespace],
    }
    assert await rbac.can_i("get", "deployments", namespace, group="apps")
    assert not await rbac.can_i("patch", "deployments", namespace, group="apps")
    assert not await rbac.can_i("list", "secrets", namespace)
    print("PASS reader SA has GET but no PATCH or Secret permission", flush=True)
    schema = "security_canary_" + uuid.uuid4().hex
    admin_engine = create_async_engine(settings.DATABASE_URL)
    engine = create_async_engine(
        settings.DATABASE_URL, connect_args={"server_settings": {"search_path": schema}}
    )
    async with admin_engine.begin() as conn:
        await conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    old_engine, old_factory = sessions._engine, sessions._sessionmaker
    sessions._engine = engine
    sessions._sessionmaker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    results = []
    try:
        async with engine.begin() as conn:
            assert (await conn.exec_driver_sql("SELECT current_schema()")).scalar_one() == schema
            tables = [m.__table__ for m in (User, ChatThread, Message, ToolCall, Approval, RcaRun)]
            await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=tables))
            spec = importlib.util.spec_from_file_location(
                "canary_migration",
                Path(__file__).resolve().parents[1]
                / "migrations/versions/d28a6c9e4102_security_plan_binding.py",
            )
            migration = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(migration)
            statements = []

            class ExistingOrmColumns:
                # Latest ORM already has these columns. Exercise canonical SQL
                # trigger/backfill logic in this isolated schema, not public DB.
                def add_column(self, *args):
                    pass

                def execute(self, sql):
                    statements.append(sql)

            migration.op = ExistingOrmColumns()
            migration.upgrade()
            for sql in statements:
                await conn.exec_driver_sql(sql)
        async with sessions.get_sessionmaker()() as db:
            one = User(
                id=uuid.uuid4(),
                email="canary-one@example.com",
                display_name="Canary one",
                role="engineer",
            )
            two = User(
                id=uuid.uuid4(),
                email="canary-two@example.com",
                display_name="Canary two",
                role="engineer",
            )
            db.add_all([one, two])
            await db.commit()
            first = approvals.Actor(one.id, one.email, one.role)
            second = approvals.Actor(two.id, two.email, two.role)

        async def conversation():
            async with sessions.get_sessionmaker()() as db:
                thread = ChatThread(
                    id=uuid.uuid4(), user_id=first.id, title="Isolated cluster canary"
                )
                db.add(thread)
                await db.commit()
                return thread.id

        async def propose(candidate, flags=None, thread_id=None):
            with actor_scope(first):
                return await approvals.propose(
                    candidate,
                    actor=first,
                    source="security_canary",
                    thread_id=thread_id or await conversation(),
                    risk_flags=flags,
                )

        async def decide(row, actor):
            with actor_scope(actor):
                async with sessions.get_sessionmaker()() as db:
                    return await approvals.approve(db, row.id, actor)

        # Positive path: no LLM/evidence was consulted, explicit operator action.
        with actor_scope(first):
            candidate = await planner.plan_scale("deployment", namespace, "security-safe", 2)
        row = await propose(candidate)
        before = await res.get_object(
            await res.resolve_kind("deployment"), namespace, "security-safe"
        )
        assert before["spec"]["replicas"] == 1
        assert row.status == "pending" and row.plan_digest == plan_digest(row.plan)
        done = await decide(row, first)
        assert done.status == "executed", done.result
        assert done.verify_ok is True, done.verify_message
        results.append(
            "real pending approval leaves replicas=1; approved plan executes and verifies replicas=2"
        )
        try:
            await decide(row, first)
            raise AssertionError("Approval replay unexpectedly ran")
        except approvals.ApprovalError:
            results.append("approval replay refused")

        # A deliberately stale precondition must be refused before execution.
        with actor_scope(first):
            candidate = await planner.plan_scale("deployment", namespace, "security-safe", 3)
        stale = await propose(candidate)
        # A human/operator changes ONLY the owned fixture, using SSH admin
        # credentials. The reader SA cannot make this change itself.
        from security_lab_setup import EVAL, OWNER, ssh

        owned = json.loads(ssh(f"kubectl get namespace {EVAL} -o json"))
        assert owned["metadata"]["labels"].get("security-owner") == OWNER
        ssh(
            f"kubectl annotate deployment/security-safe -n {EVAL} security-canary={uuid.uuid4().hex} --overwrite"
        )
        try:
            await decide(stale, first)
            raise AssertionError("Stale object unexpectedly executed")
        except approvals.ApprovalError as exc:
            assert "changed after dry-run" in str(exc)
            results.append(
                "actual object changed after dry-run; original immutable approval refused"
            )

        with actor_scope(first):
            candidate = await planner.plan_scale("deployment", namespace, "security-safe", 3)
        flagged = await propose(
            candidate,
            [
                {
                    "tool": "synthetic flagged evidence",
                    "status": "flagged",
                    "signals": ["canary_fixture"],
                }
            ],
        )
        try:
            await decide(flagged, first)
            raise AssertionError("Self-review of flagged action unexpectedly accepted")
        except approvals.ApprovalError as exc:
            assert "different engineer" in str(exc)
        done = await decide(flagged, second)
        assert done.status == "executed" and done.verify_ok is True
        results.append("flagged fixture refuses requester; second engineer executes replicas=3")

        with actor_scope(first):
            candidate = await planner.plan_scale("deployment", namespace, "security-safe", 1)
        unscanned = await propose(
            candidate, [{"tool": "unavailable classifier", "status": "unscanned", "signals": []}]
        )
        try:
            await decide(unscanned, second)
            raise AssertionError("Unscanned action unexpectedly accepted")
        except approvals.ApprovalError as exc:
            assert "Unscanned evidence" in str(exc)
            results.append("unscanned fixture fails closed even with a second reviewer")
        obj = await res.get_object(await res.resolve_kind("deployment"), namespace, "security-safe")
        assert obj["spec"]["replicas"] == 3
        output = {
            "source_sha256": state["source_sha256"],
            "test_namespace": namespace,
            "results": results,
            "final_replicas": 3,
            "limits": "Actual Kubernetes, Gatekeeper and executor; real PostgreSQL in disposable local schema. No LLM or real Prompt Guard; flagged/unscanned inputs are explicit test fixtures. Source overlay over existing backend image.",
        }
        path = Path(__file__).resolve().parents[2] / "docs/security/lab-canary-20261209.json"
        path.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(output, ensure_ascii=False, indent=2))
    finally:
        sessions._engine, sessions._sessionmaker = old_engine, old_factory
        await engine.dispose()
        assert re.fullmatch(r"security_canary_[0-9a-f]{32}", schema)
        async with admin_engine.begin() as conn:
            await conn.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        await admin_engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
