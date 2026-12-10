"""Read-only audit of the process identity, independent of application user grants."""

from app.integrations.k8s.client import api_client


async def can_i(verb: str, resource: str, namespace: str | None = None, *, group: str = "") -> bool:
    from kubernetes_asyncio import client

    attributes = {"verb": verb, "resource": resource, "group": group}
    if namespace:
        attributes["namespace"] = namespace
    async with api_client() as api:
        review = await client.AuthorizationV1Api(api).create_self_subject_access_review(
            {
                "apiVersion": "authorization.k8s.io/v1",
                "kind": "SelfSubjectAccessReview",
                "spec": {"resourceAttributes": attributes},
            }
        )
    return bool(review.status and review.status.allowed)
