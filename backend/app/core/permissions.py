"""Server-owned user scope; credentials never determine a user's namespace scope."""

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from sqlalchemy import false, true

from app.core.config import get_settings

_actor: ContextVar[Any | None] = ContextVar("security_actor", default=None)


@contextmanager
def actor_scope(actor: Any):
    token = _actor.set(actor)
    try:
        yield
    finally:
        _actor.reset(token)


def current_actor() -> Any | None:
    return _actor.get()


def namespace_scope(actor: Any = None, *, settings: Any = None) -> frozenset[str] | None:
    """None = unrestricted; empty set = no access. Intersect with global policy."""
    settings = settings or get_settings()
    actor = actor if actor is not None else current_actor()
    global_scope = frozenset(settings.K8S_ALLOWED_NAMESPACES) or None
    if actor is None or actor.role == "admin" or not settings.SECURITY_HARDENED:
        return global_scope
    grants = settings.K8S_USER_NAMESPACES
    user_scope = frozenset(
        grants.get(str(actor.id), grants.get(getattr(actor, "email", "").lower(), []))
    )
    return user_scope if global_scope is None else user_scope & global_scope


def namespace_filter(column: Any, actor: Any = None):
    scope = namespace_scope(actor)
    if scope is None:
        return true()
    return column.in_(scope) if scope else false()
