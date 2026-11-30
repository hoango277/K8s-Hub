# Module: Observability (of the LLM / Agent)

> **This module's scope = monitoring the AI itself**, not monitoring the K8s cluster.
>
> - Monitoring the target K8s cluster (evidence source for RCA) → `app/integrations/prometheus`, `app/integrations/loki`, `app/integrations/tempo`
> - Monitoring the health of the K8s-Hub app itself → `app/core/telemetry.py`

Everything about the AI — prompts, model, tool calls, tokens, cost, latency per step, grouped by user and
by conversation — is sent to **Langfuse** and read in the Langfuse UI. K8s-Hub has no page of its own for
it: a second dashboard would be a copy that drifts from the first (decided 11/11/2026).

What actually changed on the cluster is not Langfuse's job: it is the `approvals` table (plan, dry-run
diff, who approved, result, the state before the change and its revert), shown on the Approvals page.

| File | Responsibility |
|---|---|
| `langfuse_client.py` | One OpenTelemetry `TracerProvider` with Langfuse plugged in; the LangGraph `CallbackHandler`; user/session/tag attributes |
| `tracing.py` | Generate the `trace_id` BEFORE the graph runs, so the `messages` row and the Langfuse trace share one id |

Langfuse being off or unreachable must never break chat or RCA: every helper returns `None` and the graph
runs without a callback.
