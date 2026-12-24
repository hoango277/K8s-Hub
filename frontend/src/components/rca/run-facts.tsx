"use client";

import { EventMark, when } from "@/components/rca/causal-graph";
import { Dependencies } from "@/components/rca/dependencies";
import { Fold, clock, entityLabel } from "@/components/rca/shared";
import { Badge } from "@/components/ui/badge";
import type { RcaEvent, RcaGraph, RcaServiceRanking } from "@/types/rca";

/** Evidence sources, as the detectors name them. */
const SOURCE: Record<string, string> = {
  k8s: "Kubernetes state",
  events: "Kubernetes events",
  prometheus: "Prometheus",
  loki: "Loki logs",
  tempo: "Tempo traces",
  argocd: "Argo CD",
  helm: "Helm",
  approvals: "K8s-Hub approvals",
};

/** What the graph was made from: one line each, the events open. */
export function RunFacts({ graph, end }: { graph: RcaGraph; end: string }) {
  // A service only BARO noticed is in BARO's own list.
  const found = graph.events.filter((e) => e.type !== "MetricAnomaly");
  return (
    <div className="space-y-1 border-t pt-3">
      {found.length > 0 && (
        <Fold defaultOpen summary={`Events found (${found.length})`}>
          <Events events={found} seeds={graph.seeds} end={end} />
        </Fold>
      )}
      {graph.baro && (
        <Fold summary="Services that moved most (BARO)">
          <ServiceRanking ranking={graph.baro} />
        </Fold>
      )}
      {graph.namespaces && (
        <Fold summary="Which service calls which">
          <Dependencies namespaces={graph.namespaces} dependencies={graph.dependencies ?? []} />
        </Fold>
      )}
    </div>
  );
}

function Events({ events, seeds, end }: { events: RcaEvent[]; seeds: string[]; end: string }) {
  return (
    <Table
      label="Events found, oldest first"
      head={["Time", "What", "Where", "Read from", "What it saw"]}
      rows={[...events]
        .sort((a, b) => a.start.localeCompare(b.start))
        .map((ev) => {
          const quote = ev.evidence[0];
          return [
            <span key="time" className="text-xs tabular-nums">
              {when(ev, end).replace("At ", "")}
            </span>,
            <span key="what" className="flex items-start gap-2">
              <EventMark category={ev.category} linked={ev.in_graph} size={20} />
              <span>
                <span className="block font-medium">{ev.title}</span>
                {seeds.includes(ev.id) && <Badge tone="danger">Symptom</Badge>}
                {!ev.in_graph && <span className="text-xs text-[var(--muted-foreground)]">Explains no symptom</span>}
              </span>
            </span>,
            entityLabel(ev.entity),
            SOURCE[quote?.source] ?? quote?.source ?? "",
            quote?.text ?? ev.summary,
          ];
        })}
    />
  );
}

function ServiceRanking({ ranking }: { ranking: RcaServiceRanking }) {
  if (ranking.services.length === 0)
    return <p className="pb-2 text-sm text-[var(--muted-foreground)]">{ranking.note || "No service stood out."}</p>;
  return (
    <Table
      label="Services that moved most"
      head={["No.", "Service", `What moved${ranking.anomaly_at ? ` since ${clock(ranking.anomaly_at)}` : ""}`]}
      rows={ranking.services.map((s) => [
        s.rank,
        `${s.namespace}/${s.name}`,
        <span key="signal">
          {s.signal}
          {s.template && <span className="block break-all font-mono text-xs text-[var(--muted-foreground)]">{s.template}</span>}
        </span>,
      ])}
    />
  );
}

function Table({ label, head, rows }: { label: string; head: string[]; rows: React.ReactNode[][] }) {
  return (
    <div className="mb-3 overflow-x-auto rounded-lg border bg-[var(--card)]">
      <table aria-label={label} className="w-full min-w-[40rem] text-sm">
        <thead>
          <tr className="border-b text-left text-xs text-[var(--muted-foreground)]">
            {head.map((h) => (
              <th key={h} scope="col" className="break-words px-3 py-2 font-medium">
                {h}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((cells, r) => (
            <tr key={r} className="border-b align-top last:border-0">
              {cells.map((cell, i) => (
                <td key={i} className="break-words px-3 py-2">
                  {cell}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
