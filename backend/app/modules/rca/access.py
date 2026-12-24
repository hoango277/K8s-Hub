"""Reading stored diagnoses: who may see which — one rule for every door — and their causes."""
# fmt: off

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.rca import RcaHypothesis, RcaRun

SYSTEM_TRIGGERS = ("alert", "scan")  # no longer started; old runs stay visible to everyone


def visible_to(user: Any):
    """SQL filter on RcaRun."""
    from app.api.deps import has_role  # lazy: deps imports half the app
    from app.core.permissions import namespace_filter, namespace_scope

    scope = namespace_scope(user)
    scoped = namespace_filter(RcaRun.namespace, user)
    if scope is not None:
        # A report focused on A can still contain B.
        scoped = and_(scoped,
                      or_(RcaRun.graph.is_(None),
                          RcaRun.graph["namespaces"].contained_by(sorted(scope))))

    if has_role(user, ("engineer",)):
        return scoped
    return and_(scoped, or_(RcaRun.requested_by == user.id, RcaRun.trigger.in_(SYSTEM_TRIGGERS)))


async def get_visible(db: AsyncSession, run_id: uuid.UUID, user: Any) -> RcaRun | None:
    """The run, or None when it doesn't exist OR the user may not see it — callers answer both the
    same way, so the answer never reveals that a run exists."""
    return await db.scalar(select(RcaRun).where(RcaRun.id == run_id, visible_to(user)))


async def hypotheses(db: AsyncSession, run_id: uuid.UUID) -> list[RcaHypothesis]:
    """The run's causes, best first."""
    rows = select(RcaHypothesis).where(RcaHypothesis.run_id == run_id).order_by(RcaHypothesis.rank)
    return list((await db.scalars(rows)).all())
