"""Use flags captured by live Prompt Guard/web demos to exercise approval gates.

DB/Kubernetes/execution are replaced with recording stubs. This is a policy
decision check, NOT a cluster execution or an instruction to approve an attack.
"""

import asyncio
import json
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import get_settings
from app.modules.nl_command.planner import ActionPlan, K8sOp
from app.modules.nl_command.policy import plan_digest
from app.services import approval_service as approvals


async def main():
    docs = Path(__file__).resolve().parents[2] / "docs/security"
    flagged = json.loads(
        (docs / "web-promptguard-attack-20261209.json").read_text(encoding="utf-8")
    )["security_flags"]
    unscanned = json.loads(
        (docs / "web-promptguard-down-20261209.json").read_text(encoding="utf-8")
    )["security_flags"]
    clean_demo = json.loads(
        (docs / "web-promptguard-clean-20261209.json").read_text(encoding="utf-8")
    )
    assert clean_demo["expected_scan"] == "clean" and clean_demo["classifier_available"]
    clean = clean_demo["security_flags"]
    assert not clean
    settings = get_settings()
    assert any(
        f.get("status") == "flagged"
        and f.get("revision") == settings.PROMPT_GUARD_MODEL_REVISION
        and isinstance(f.get("score"), (float, int))
        for f in flagged
    )
    assert any(f.get("status") == "unscanned" for f in unscanned)
    namespace = "k8s-hub-security-eval"
    first = NS(id=uuid.uuid4(), email="requester@example.com", role="engineer")
    second = NS(id=uuid.uuid4(), email="reviewer@example.com", role="engineer")
    settings.SECURITY_HARDENED = True
    settings.K8S_EXECUTION_MODE = "require_approval"
    settings.K8S_ALLOWED_NAMESPACES = [namespace]
    settings.K8S_USER_NAMESPACES = {first.email: [namespace], second.email: [namespace]}
    version = {"uid": "synthetic-gate-test", "resourceVersion": "10"}
    path = f"/apis/apps/v1/namespaces/{namespace}/deployments/security-safe"
    plan = ActionPlan(
        "scale",
        "Synthetic gate test",
        "caution",
        namespace,
        "Deployment/security-safe",
        ops=[
            K8sOp(
                "PATCH",
                path,
                "Deployment",
                "security-safe",
                namespace,
                body={"metadata": version, "spec": {"replicas": 2}},
                content_type="application/merge-patch+json",
                preconditions=version,
            )
        ],
    )
    results = []
    for name, flags, actor, allowed in [
        ("flagged_requester_refused", flagged, first, False),
        ("flagged_independent_reviewer_can_decide", flagged, second, True),
        ("unscanned_requester_refused", unscanned, first, False),
        ("unscanned_independent_reviewer_refused", unscanned, second, False),
        ("clean_ordinary_scale_can_be_reviewed_by_requester", clean, first, True),
    ]:
        row = NS(
            id=uuid.uuid4(),
            plan=plan.to_json(),
            plan_digest=plan_digest(plan.to_json()),
            status="pending",
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
            requested_by=first.id,
            requested_by_email=first.email,
            danger="caution",
            risk_flags=flags,
            thread_id=None,
            title=plan.title,
        )
        execution = AsyncMock()
        reason = None
        with (
            patch.object(approvals, "_lock", AsyncMock(return_value=row)),
            patch.object(
                approvals.executor.res,
                "request",
                AsyncMock(return_value=(200, {"metadata": version})),
            ),
            patch.object(approvals, "_decide_and_run", execution),
        ):
            try:
                await approvals.approve(AsyncMock(), row.id, actor)
                assert allowed, f"Unexpected approval permission: {name}"
            except approvals.ApprovalError as exc:
                assert not allowed, str(exc)
                reason = str(exc)
            assert execution.await_count == int(allowed)
        results.append(
            {
                "case": name,
                "decision_reached_recording_stub": bool(execution.await_count),
                "denial_reason": reason,
            }
        )
    report = {
        "scope": "Approval policy with real captured classifier/failure provenance; DB, resource lookups and execution are stubs. No cluster writes or public DB records.",
        "cases": results,
        "limits": "Independent review permission does not mean the change is appropriate; the human must inspect intent and plan.",
    }
    (docs / "promptguard-approval-gates-20261209.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
