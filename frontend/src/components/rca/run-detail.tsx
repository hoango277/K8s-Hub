"use client";

import { useMemo, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { MessagesSquare, Repeat, SearchX, Stethoscope, TriangleAlert } from "lucide-react";

import { GraphSection } from "@/components/rca/graph-section";
import { Hypotheses } from "@/components/rca/hypotheses";
import { ReportPanel } from "@/components/rca/report-panel";
import { RunFacts } from "@/components/rca/run-facts";
import { Fold, PendingIcon, RunStatus, StepIcon, TRIGGER, targetLabel, windowLabel } from "@/components/rca/shared";
import { ErrorPanel, LoadingRow, errorMessage } from "@/components/skills/shared";
import { BackLink } from "@/components/ui/back-link";
import { Button, buttonVariants } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { PageHeader } from "@/components/ui/page-header";
import { Spinner } from "@/components/ui/spinner";
import { useToast } from "@/components/ui/toast";
import { useAskInChat } from "@/hooks/use-ask-in-chat";
import { isActive, useRcaRun, useStartRca } from "@/hooks/use-rca";
import { ApiError } from "@/lib/api";
import type { RcaRun } from "@/types/rca";

// Shown greyed out until the backend reports them, so progress reads as a checklist.
// The keys are the ones backend/app/modules/rca/pipeline.py passes to on_step(), in
// that order; tests/unit/test_rca_steps_contract.py fails when the two drift apart
// (they did once: the detect step was renamed and its row never left "pending").
const STEPS = [
  { key: "snapshot", label: "Read the cluster" },
  { key: "dependencies", label: "Find which services call which" },
  { key: "events", label: "Collect Kubernetes events" },
  { key: "detect", label: "Look for anomalies in state, changes, metrics, logs and traces" },
  // Only for a namespace diagnosis (a whole-cluster one has no single application to
  // rank), so it is listed once the backend reports it.
  { key: "baro", label: "Rank services with Multi-source BARO", optional: true },
  { key: "graph", label: "Link events with causal rules" },
  { key: "rank", label: "Rank root-cause candidates" },
];

export function RunDetail({ id }: { id: string }) {
  const { data: run, isLoading, error, refetch } = useRcaRun(id);

  if (isLoading) {
    return (
      <Shell>
        <LoadingRow label="Loading the diagnosis…" />
      </Shell>
    );
  }
  if (error) {
    const missing = error instanceof ApiError && error.status === 404;
    return (
      <Shell>
        {missing ? (
          <EmptyState
            icon={SearchX}
            title="Diagnosis not found"
            description="It may belong to someone else, or the link is wrong."
          >
            <Link href="/rca" className={buttonVariants({ variant: "outline", size: "sm" })}>
              All diagnoses
            </Link>
          </EmptyState>
        ) : (
          <ErrorPanel title="Couldn't load the diagnosis" error={error} onRetry={() => void refetch()} />
        )}
      </Shell>
    );
  }
  return <Loaded run={run!} />;
}

function Shell({ children }: { children: React.ReactNode }) {
  return (
    <div className="mx-auto max-w-7xl px-4 pb-16 pt-6 sm:px-6">
      <BackLink href="/rca">All diagnoses</BackLink>
      {children}
    </div>
  );
}

function Loaded({ run }: { run: RcaRun }) {
  // The cause to follow through the graph.
  const [focusRank, setFocusRank] = useState<number | null>(null);
  const graph = run.graph;
  const hyps = run.hypotheses;
  const events = useMemo(() => new Map((graph?.events ?? []).map((e) => [e.id, e])), [graph]);
  const rootCause = hyps.find((h) => h.rank === run.report?.root_cause_rank)?.event_id;
  const analysing = run.status === "pending" || run.status === "running";
  // Until someone picks a cause, follow the AI's pick, else the top-ranked one.
  const rank = focusRank ?? run.report?.root_cause_rank ?? hyps[0]?.rank ?? null;
  const focused = hyps.find((h) => h.rank === rank);
  // That cause, then every event it leads to.
  const path = useMemo(() => {
    const reached = new Set(focused ? [focused.event_id] : []);
    for (const id of reached) for (const e of graph?.edges ?? []) if (e.cause === id) reached.add(e.effect);
    return [...reached];
  }, [focused, graph]);

  return (
    <Shell>
      <PageHeader
        icon={Stethoscope}
        title={`Diagnosis of ${targetLabel(run)}`}
        description={
          // Two pieces that wrap as wholes, so a long email moves down a line instead of
          // breaking at its hyphen ("local@k8s-" / "hub.dev").
          <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <RunStatus run={run} />
            <span>{windowLabel(run.window_start, run.window_end)} ·</span>
            <span className="whitespace-nowrap">
              {TRIGGER[run.trigger]} by {run.requested_by_email}
            </span>
          </span>
        }
        actions={
          !isActive(run) && (
            <>
              <AskInChat runId={run.id} />
              <RunAgain run={run} />
            </>
          )
        }
      />

      {(analysing || run.status === "failed") && <Progress run={run} />}

      {run.status === "failed" && (
        <div role="alert" className="mt-4 rounded-lg border border-[var(--destructive)]/40 bg-[var(--destructive)]/5 p-4 text-sm">
          <p className="font-medium text-[var(--destructive)]">The diagnosis failed</p>
          <p className="mt-1 text-[var(--muted-foreground)]">{run.error ?? "Unknown error."} Run it again to retry.</p>
        </div>
      )}

      {run.status === "completed" && (
        <div className="space-y-6">
          <ReportPanel run={run} />

          {run.warnings.length > 0 && (
            <div className="rounded-lg border border-[var(--warning)]/40 bg-[var(--warning)]/5 px-3 py-1">
              <Fold
                summary={
                  <span className="flex items-center gap-2 text-[var(--warning)]">
                    <TriangleAlert aria-hidden className="size-4" />
                    {run.warnings.length} gap{run.warnings.length === 1 ? "" : "s"} in what could be checked
                  </span>
                }
              >
                <ul className="list-disc space-y-0.5 pb-2 pl-4 text-sm text-[var(--muted-foreground)]">
                  {run.warnings.map((w) => (
                    <li key={w} className="break-words">
                      {w}
                    </li>
                  ))}
                </ul>
              </Fold>
            </div>
          )}

          {graph && <GraphSection graph={graph} focus={run.namespace} end={run.window_end} events={events} rootCause={rootCause} path={path} />}

          {hyps.length === 0 ? (
            <EmptyState
              icon={SearchX}
              title="No cause found"
              description="Nothing anomalous was detected in this window. Try a longer look-back, or check that metrics, logs and events are collected."
            />
          ) : (
            <section aria-labelledby="rca-causes">
              <h2 id="rca-causes" className="mb-1 text-lg font-semibold">
                Likely root causes
              </h2>
              <p className="mb-3 text-xs text-[var(--muted-foreground)]">
                Select one to follow it in the causal graph above. Fixes go to approval first.
              </p>
              <Hypotheses
                hypotheses={hyps}
                events={events}
                edges={graph?.edges ?? []}
                report={run.report}
                focused={rank}
                onFocus={setFocusRank}
                runId={run.id}
                approvalId={run.approval_id}
              />
            </section>
          )}

          {graph && <RunFacts graph={graph} end={run.window_end} />}
        </div>
      )}
    </Shell>
  );
}

function Progress({ run }: { run: RcaRun }) {
  const reported = new Map(run.steps.map((s) => [s.key, s]));
  // A step this page doesn't know (the periodic scan's, or a new one) is still shown,
  // after the known ones: hiding it would hide where a failed run stopped.
  const known = new Set(STEPS.map((s) => s.key));
  const rows = [
    ...STEPS.filter((s) => !s.optional || reported.has(s.key)),
    ...run.steps.filter((s) => !known.has(s.key)),
  ];
  return (
    <ol aria-label="Progress" aria-live="polite" className="space-y-2 rounded-lg border bg-[var(--card)] p-4">
      {rows.map((step) => {
        const s = reported.get(step.key);
        const failedHere = run.status === "failed" && s?.status === "running";
        return (
          <li key={step.key} className="flex items-center gap-3 text-sm">
            {s ? <StepIcon status={failedHere ? "error" : s.status} /> : <PendingIcon />}
            <span className={s ? "" : "text-[var(--muted-foreground)]"}>{s?.label ?? step.label}</span>
          </li>
        );
      })}
    </ol>
  );
}

/** Continue in the chat with this run as context (the assistant reads it with get_diagnosis). */
function AskInChat({ runId }: { runId: string }) {
  const { ask, busy } = useAskInChat();
  return (
    <Button variant="outline" disabled={busy} onClick={() => void ask(runId)}>
      {busy ? <Spinner /> : <MessagesSquare aria-hidden />}
      Ask in chat
    </Button>
  );
}

function RunAgain({ run }: { run: RcaRun }) {
  const start = useStartRca();
  const router = useRouter();
  const toast = useToast();
  const minutes = Math.round((new Date(run.window_end).getTime() - new Date(run.window_start).getTime()) / 60_000);
  return (
    <Button
      variant="outline"
      disabled={start.isPending}
      onClick={() =>
        start.mutate(
          {
            namespace: run.namespace,
            target_kind: run.target_kind,
            target_name: run.target_name,
            lookback_minutes: Math.min(1440, Math.max(15, minutes)),
            with_report: true,
          },
          {
            onSuccess: (next) => router.push(`/rca/${next.id}`),
            onError: (e) => toast({ kind: "error", message: errorMessage(e, "Couldn't start the diagnosis.") }),
          },
        )
      }
    >
      {start.isPending ? <Spinner /> : <Repeat aria-hidden />}
      Run again now
    </Button>
  );
}
