"""Deterministic validation outside the LLM, shared by backend and executor."""

import hashlib
import json
import re
from typing import Any

from app.core.config import get_settings
from app.modules.nl_command.guardrails import check_write_namespace
from app.modules.nl_command.planner import ActionPlan
from app.modules.tools.guard import ToolInputError, check_name

KINDS = frozenset(
    {"scale", "restart", "set_image", "delete_pod", "delete", "apply", "command", "mcp"}
)


def plan_digest(plan: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(plan, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def validate_plan(plan: ActionPlan) -> None:
    settings = get_settings()
    if plan.kind not in KINDS:
        raise ToolInputError("Unknown action verb.")
    if not settings.SECURITY_HARDENED:
        return
    if plan.kind == "mcp":
        if not plan.mcp or plan.ops or plan.argv:
            raise ToolInputError("Invalid MCP plan.")
        return
    if settings.SECURITY_ALLOW_FREEFORM_ACTIONS:
        return
    if plan.kind not in {"scale", "restart", "set_image", "delete_pod"}:
        raise ToolInputError(
            "Free-form manifests, commands and generic deletion are disabled by security policy."
        )
    if len(plan.ops) != 1 or plan.argv or plan.mcp:
        raise ToolInputError("A remediation plan must contain exactly one structured operation.")
    op = plan.ops[0]
    if not op.namespace or plan.namespace != op.namespace:
        raise ToolInputError("Action namespace does not match its target.")
    check_write_namespace(op.namespace)
    check_name(op.kind, op.name)
    if plan.kind == "delete_pod":
        expected = f"/api/v1/namespaces/{op.namespace}/pods/{op.name}"
        if op.kind != "Pod" or op.method != "DELETE":
            raise ToolInputError("Only a named Pod may be deleted.")
        if set(op.body or {}) - {"apiVersion", "kind", "preconditions", "propagationPolicy"}:
            raise ToolInputError("Unsupported deletion options.")
    else:
        plurals = {
            "Deployment": "deployments",
            "StatefulSet": "statefulsets",
            "DaemonSet": "daemonsets",
        }
        if op.kind not in plurals or op.method != "PATCH":
            raise ToolInputError("Unsupported workload operation.")
        expected = f"/apis/apps/v1/namespaces/{op.namespace}/{plurals[op.kind]}/{op.name}"
        body = op.body or {}
        if not isinstance(body, dict) or set(body) - {"metadata", "spec"}:
            raise ToolInputError("Unexpected patch fields.")
        if set(body.get("metadata", {})) - {"resourceVersion", "uid"}:
            raise ToolInputError("Unexpected metadata changes.")
        spec = body.get("spec", {})
        if plan.kind == "scale":
            if (
                set(spec) != {"replicas"}
                or type(spec["replicas"]) is not int
                or not 0 <= spec["replicas"] <= 50
            ):
                raise ToolInputError("Invalid replica change.")
        elif plan.kind == "restart":
            template = spec.get("template", {})
            meta = template.get("metadata", {})
            annotations = meta.get("annotations", {})
            if (
                set(spec) != {"template"}
                or set(template) != {"metadata"}
                or set(meta) != {"annotations"}
                or set(annotations) != {"kubectl.kubernetes.io/restartedAt"}
                or not isinstance(annotations["kubectl.kubernetes.io/restartedAt"], str)
            ):
                raise ToolInputError("Restart may change only its timestamp annotation.")
        else:
            template = spec.get("template", {})
            pod = template.get("spec", {})
            containers = pod.get("containers", [])
            if (
                set(spec) != {"template"}
                or set(template) != {"spec"}
                or set(pod) != {"containers"}
                or len(containers) != 1
                or set(containers[0]) != {"name", "image"}
            ):
                raise ToolInputError("Image changes may change only one container image.")
            image = containers[0]["image"]
            if not isinstance(image, str) or not re.fullmatch(
                r"[a-zA-Z0-9][a-zA-Z0-9._\-/:@]{0,254}", image
            ):
                raise ToolInputError("Invalid image reference.")
            prefixes = settings.K8S_ALLOWED_IMAGE_PREFIXES
            if not any(
                image.startswith(p.rstrip("/") + delimiter)
                for p in prefixes
                for delimiter in ("/", ":", "@sha256:")
            ):
                raise ToolInputError("Image repository is not in K8S_ALLOWED_IMAGE_PREFIXES.")
    if op.path != expected or (op.read_path and op.read_path != expected) or op.query:
        raise ToolInputError("Operation path or query does not match the approved target.")
