"""Which proposals may run without a human in K8S_EXECUTION_MODE=auto.

Fixes from RCA and reverts are built by K8s-Hub, not asked for in words, so
they must always wait for someone to read the diff — even when the engineer
who clicked "Propose" could approve a change of their own right away.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace as NS

import pytest

from app.modules.rca import remediation
from app.services import approval_service
from app.services.approval_service import Actor, auto_executes

ENGINEER = Actor(id=uuid.uuid4(), email="eng@example.com", role="engineer")
USER = Actor(id=uuid.uuid4(), email="user@example.com", role="user")
ADMIN = Actor(id=uuid.uuid4(), email="admin@example.com", role="admin")


@pytest.fixture
def mode(monkeypatch):
    def set_mode(execution_mode: str = "auto", hardened: bool = False) -> None:
        settings = NS(K8S_EXECUTION_MODE=execution_mode, SECURITY_HARDENED=hardened)
        monkeypatch.setattr(approval_service, "get_settings", lambda: settings)

    return set_mode


def test_auto_mode_runs_an_engineers_own_unflagged_change(mode):
    mode("auto")
    assert auto_executes(ENGINEER, None, allowed=True)
    assert auto_executes(ADMIN, [], allowed=True)


@pytest.mark.parametrize(
    ("actor", "flags", "allowed", "execution_mode", "hardened"),
    [
        (ENGINEER, None, False, "auto", False),  # RCA fix or revert: caller forbids it
        (USER, None, True, "auto", False),  # a user can't approve their own change
        (ENGINEER, [{"tool": "get_pod_logs", "signals": ["addresses_ai"]}], True, "auto", False),
        (ENGINEER, None, True, "require_approval", False),
        (ENGINEER, None, True, "auto", True),  # hardened mode never auto-executes
    ],
)
def test_everything_else_waits_for_a_human(mode, actor, flags, allowed, execution_mode, hardened):
    mode(execution_mode, hardened)
    assert not auto_executes(actor, flags, allowed=allowed)


def test_rca_fix_proposed_by_an_engineer_is_never_auto_executed(monkeypatch):
    plan = NS(title="Roll back image")
    monkeypatch.setattr(remediation, "build_plan", lambda fix: _done(plan))
    monkeypatch.setattr("app.core.permissions.current_actor", lambda: ENGINEER)
    calls = []

    async def fake_propose(p, **kw):
        calls.append((p, kw))
        return NS(id="a1")

    monkeypatch.setattr(approval_service, "propose", fake_propose)
    fix = NS(id="fix-1")
    asyncio.run(
        remediation.propose(
            fix, requested_by=ENGINEER.id, email=ENGINEER.email, request_text="why?"
        )
    )
    [(p, kw)] = calls
    assert p is plan and kw["source"] == "rca"
    assert kw["allow_auto_execute"] is False
    # The real role stays, so the namespace scope check sees the engineer's grants.
    assert kw["actor"].role == "engineer"


def test_rca_fix_without_a_logged_in_caller_is_proposed_as_a_user(monkeypatch):
    monkeypatch.setattr(remediation, "build_plan", lambda fix: _done(NS(title="Scale up")))
    monkeypatch.setattr("app.core.permissions.current_actor", lambda: None)
    calls = []

    async def fake_propose(p, **kw):
        calls.append(kw)
        return NS(id="a2")

    monkeypatch.setattr(approval_service, "propose", fake_propose)
    asyncio.run(
        remediation.propose(
            NS(id="fix-2"), requested_by=None, email="alertmanager", request_text=""
        )
    )
    [kw] = calls
    assert kw["actor"].role == "user" and kw["allow_auto_execute"] is False


async def _done(value):
    return value
