"""Checks every built-in tool applies before touching the cluster.

One place, so the namespace restriction can't be implemented slightly
differently (or forgotten) in each tool.
"""

from __future__ import annotations

import re

from app.core.config import get_settings

# Kubernetes object and namespace names (DNS-1123 subdomain / label).
_NAME = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")
_NAMESPACE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")


class ToolInputError(ValueError):
    """Bad input from the model or the user. The message is shown as-is."""


def allowed_namespaces() -> list[str]:
    from app.core.permissions import namespace_scope

    scope = namespace_scope(settings=get_settings())
    if scope == frozenset():
        raise ToolInputError("This user has no namespace grants. Ask an administrator.")
    return sorted(scope) if scope is not None else []


def check_cluster_access() -> None:
    from app.core.permissions import current_actor

    actor = current_actor()
    if get_settings().SECURITY_HARDENED and actor is not None and actor.role != "admin":
        raise ToolInputError("Cluster-scoped reads require an administrator.")


def check_namespace(namespace: str) -> str:
    if not _NAMESPACE.match(namespace or ""):
        raise ToolInputError(f"Invalid namespace: {namespace!r}.")
    allowed = allowed_namespaces()
    if allowed and namespace not in allowed:
        raise ToolInputError(
            f"Namespace {namespace!r} is not in the allowed list ({', '.join(allowed)})."
        )
    return namespace


def check_name(kind: str, name: str) -> str:
    if not _NAME.match(name or ""):
        raise ToolInputError(f"Invalid {kind} name: {name!r}.")
    return name


def clamp(value: int, low: int, high: int) -> int:
    return min(max(int(value), low), high)


__all__ = ["ToolInputError", "allowed_namespaces", "check_name", "check_namespace", "clamp"]
