"""Minimal executor application: no chat, LLM, approval DB or arbitrary command route."""

import hmac
import re
from typing import Any, Literal

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import get_settings
from app.integrations.k8s import resources as res
from app.integrations.k8s.executor_gateway import local_executor
from app.modules.nl_command.planner import ActionPlan, K8sOp
from app.modules.nl_command.policy import validate_plan
from app.modules.tools.guard import ToolInputError
from app.modules.tools.redact import redact_object

app = FastAPI(title="K8s-Hub isolated executor", docs_url=None, redoc_url=None, openapi_url=None)
_WORKLOAD = re.compile(
    r"^/apis/apps/v1/namespaces/([a-z0-9-]+)/(?P<plural>deployments|statefulsets|daemonsets)/([a-z0-9.-]+)$"
)
_POD = re.compile(r"^/api/v1/namespaces/([a-z0-9-]+)/pods/([a-z0-9.-]+)$")


class Operation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    method: Literal["PATCH", "DELETE"]
    path: str = Field(max_length=512)
    query: list[tuple[str, str]] = Field(default_factory=list, max_length=1)
    body: dict[str, Any]
    content_type: Literal[
        "application/json", "application/merge-patch+json", "application/strategic-merge-patch+json"
    ]


def operation_plan(operation: Operation) -> ActionPlan:
    settings = get_settings()
    if not settings.SECURITY_HARDENED or settings.SECURITY_ALLOW_FREEFORM_ACTIONS:
        raise ToolInputError("The isolated executor requires hardened policy.")
    if not settings.K8S_ALLOWED_NAMESPACES:
        raise ToolInputError("Executor requires explicit allowed namespaces.")
    if operation.query and operation.query != [("dryRun", "All")]:
        raise ToolInputError("Unsupported operation query.")
    match = (
        _WORKLOAD.fullmatch(operation.path)
        if operation.method == "PATCH"
        else _POD.fullmatch(operation.path)
    )
    if not match:
        raise ToolInputError("Unsupported resource path.")
    namespace, name = match[1], match[3] if operation.method == "PATCH" else match[2]
    if operation.method == "PATCH":
        kinds = {
            "deployments": "Deployment",
            "statefulsets": "StatefulSet",
            "daemonsets": "DaemonSet",
        }
        resource = kinds[match["plural"]]
        spec = operation.body.get("spec", {})
        if "replicas" in spec:
            verb = "scale"
        elif "metadata" in spec.get("template", {}):
            verb = "restart"
        else:
            verb = "set_image"
        preconditions = operation.body.get("metadata", {})
    else:
        verb, resource = "delete_pod", "Pod"
        preconditions = operation.body.get("preconditions", {})
    if set(preconditions) != {"uid", "resourceVersion"} or not all(
        isinstance(v, str) and v for v in preconditions.values()
    ):
        raise ToolInputError("UID and resourceVersion preconditions are required.")
    plan = ActionPlan(
        verb,
        verb,
        "dangerous",
        namespace,
        f"{resource}/{name}",
        ops=[
            K8sOp(
                operation.method,
                operation.path,
                resource,
                name,
                namespace,
                body=operation.body,
                content_type=operation.content_type,
                preconditions=preconditions,
            )
        ],
    )
    validate_plan(plan)
    return plan


@app.get("/healthz")
def health():
    return {"status": "ok"}


@app.post("/v1/operation")
async def execute(operation: Operation, authorization: str | None = Header(default=None)):
    expected = get_settings().K8S_EXECUTOR_TOKEN
    given = (authorization or "").removeprefix("Bearer ")
    if len(expected) < 32 or not hmac.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(401, "Invalid executor credentials")
    try:
        plan = operation_plan(operation)
        token = local_executor.set(True)
        try:
            op = plan.ops[0]
            status, current = await res.request("GET", op.path)
            version = {
                k: str((current.get("metadata") or {}).get(k, ""))
                for k in ("uid", "resourceVersion")
            }
            if status != 200 or version != op.preconditions:
                return {
                    "status": 409,
                    "data": {"message": "Target changed; create a new proposal."},
                }
            status, data = await res.request(
                op.method,
                op.path,
                body=op.body,
                query=list(operation.query),
                content_type=op.content_type,
            )
        finally:
            local_executor.reset(token)
        return {"status": status, "data": redact_object(data)}
    except (ToolInputError, res.K8sError) as exc:
        raise HTTPException(403, str(exc)) from exc
